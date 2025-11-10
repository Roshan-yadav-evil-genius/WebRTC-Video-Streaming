import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from fractions import Fraction

import av
import cv2
import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCIceCandidate, VideoStreamTrack, RTCConfiguration, RTCIceServer
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# Set the event loop policy for Windows compatibility
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Configure logging with detailed format
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# Store active WebRTC connections
active_connections = {}


# Get WSL host IP for ICE candidate configuration
def get_wsl_host_ip():
    """Get the IP address that Windows host uses to reach WSL."""
    try:
        # Method 1: Read from /etc/resolv.conf
        with open('/etc/resolv.conf', 'r') as f:
            for line in f:
                if line.startswith('nameserver'):
                    return line.split()[1]
    except:
        pass
    
    try:
        # Method 2: Get default gateway
        import subprocess
        result = subprocess.run(['ip', 'route', 'show', 'default'], 
                               capture_output=True, text=True)
        if result.returncode == 0:
            parts = result.stdout.strip().split()
            if 'via' in parts:
                idx = parts.index('via')
                if idx + 1 < len(parts):
                    return parts[idx + 1]
    except:
        pass
    
    return None

def get_wsl_ip():
    """Get the actual WSL IP address that host can use to access WSL."""
    try:
        import subprocess
        result = subprocess.run(['hostname', '-I'], 
                               capture_output=True, text=True)
        if result.returncode == 0:
            # Get first IP address (usually the main interface)
            ips = result.stdout.strip().split()
            if ips:
                # Filter out Docker/VPN IPs, prefer 172.x.x.x range (WSL2 default)
                for ip in ips:
                    if ip.startswith('172.') or ip.startswith('192.168.'):
                        return ip
                # Return first IP if no match
                return ips[0]
    except:
        pass
    return None

# Store WSL host IP (gateway IP that WSL uses to reach Windows)
WSL_HOST_IP = get_wsl_host_ip()
# Store WSL IP (IP that Windows can use to reach WSL)
WSL_IP = get_wsl_ip()

if WSL_HOST_IP:
    logger.info(f"[CONFIG] WSL Host IP (gateway): {WSL_HOST_IP}")
if WSL_IP:
    logger.info(f"[CONFIG] WSL IP (accessible from host): {WSL_IP}")
    logger.info(f"[CONFIG] Access server from host browser at: http://{WSL_IP}:8002")

# Get external IP for TURN server
def get_external_ip():
    """Get external IP address for TURN server."""
    try:
        import subprocess
        result = subprocess.run(['curl', '-s', 'https://api.ipify.org'], 
                               capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            return result.stdout.strip()
    except:
        pass
    # Fallback to WSL IP if external IP fetch fails
    return WSL_IP or "127.0.0.1"

# TURN server configuration (coturn)
TURN_EXTERNAL_IP = get_external_ip()
TURN_USERNAME = "webrtc"
TURN_PASSWORD = "webrtc123"
TURN_PORT = 3478
TURN_TLS_PORT = 5349

if TURN_EXTERNAL_IP:
    logger.info(f"[CONFIG] TURN Server External IP: {TURN_EXTERNAL_IP}")
    logger.info(f"[CONFIG] TURN Server URLs:")
    logger.info(f"[CONFIG]   - turn:{TURN_EXTERNAL_IP}:{TURN_PORT}")
    logger.info(f"[CONFIG]   - turns:{TURN_EXTERNAL_IP}:{TURN_TLS_PORT}")


class CanvasVideoTrack(VideoStreamTrack):
    """Video track that streams a black canvas with frame number painted at center."""

    def __init__(self, connection, width: int = 400, height: int = 400, fps: int = 30):
        super().__init__()
        self.connection = connection
        self.width = width
        self.height = height
        self.fps = fps
        self.frame_count = 0
        self.last_frame_time = None
        self.frame_interval = 1.0 / self.fps
    
    async def stop(self):
        """Stop the track."""
        # Handle platform differences - parent stop() may return None on Linux
        try:
            parent_stop = super().stop
            if parent_stop and callable(parent_stop):
                result = parent_stop()
                if result is not None and asyncio.iscoroutine(result):
                    await result
        except (AttributeError, TypeError):
            # Parent doesn't have stop() or it's not callable - that's fine
            pass

    async def recv(self):
        """Generate next video frame with black canvas and frame number."""
        if self.last_frame_time is None:
            self.last_frame_time = asyncio.get_event_loop().time()
        
        try:
            canvas = np.zeros((self.height, self.width, 3), dtype=np.uint8)
            canvas.fill(50)
            
            frame_text = f"Frame {self.frame_count}"
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 1.5
            font_thickness = 3
            text_color = (255, 255, 255)
            
            (text_width, text_height), _ = cv2.getTextSize(
                frame_text, font, font_scale, font_thickness
            )
            text_x = (self.width - text_width) // 2
            text_y = (self.height + text_height) // 2
            
            cv2.putText(
                canvas,
                frame_text,
                (text_x, text_y),
                font,
                font_scale,
                text_color,
                font_thickness,
                cv2.LINE_AA
            )
            
            # Display input events below frame count
            if self.connection and self.connection.input_events:
                input_font = cv2.FONT_HERSHEY_SIMPLEX
                input_font_scale = 0.5
                input_font_thickness = 1
                input_text_color = (0, 255, 255)  # Cyan
                input_y_offset = text_y + 40
                
                for idx, event in enumerate(self.connection.input_events[-3:]):  # Show last 3 events
                    event_text = self._format_input_event(event)
                    input_y = input_y_offset + (idx * 25)
                    
                    if input_y < self.height - 20:
                        cv2.putText(
                            canvas,
                            event_text,
                            (10, input_y),
                            input_font,
                            input_font_scale,
                            input_text_color,
                            input_font_thickness,
                            cv2.LINE_AA
                        )
            
            canvas_rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
            frame = av.VideoFrame.from_ndarray(canvas_rgb, format='rgb24')
            frame.pts = self.frame_count
            frame.time_base = Fraction(1, self.fps)
            
            self.frame_count += 1
            
            current_time = asyncio.get_event_loop().time()
            elapsed = current_time - self.last_frame_time
            if elapsed < self.frame_interval:
                await asyncio.sleep(self.frame_interval - elapsed)
            self.last_frame_time = asyncio.get_event_loop().time()
            
            return frame
            
        except Exception as e:
            logger.exception("Error generating video frame")
            black_frame = av.VideoFrame.from_ndarray(
                np.zeros((self.height, self.width, 3), dtype=np.uint8),
                format='rgb24'
            )
            black_frame.pts = self.frame_count
            black_frame.time_base = Fraction(1, self.fps)
            self.frame_count += 1
            return black_frame
    
    def _format_input_event(self, event: dict) -> str:
        """Format input event for display."""
        event_type = event.get("type", "")
        details = event.get("details", {})
        
        if event_type == "click":
            button = details.get("button", "unknown")
            x = details.get("x", 0)
            y = details.get("y", 0)
            return f"Input: {button.capitalize()} Click ({x}, {y})"
        elif event_type == "wheel":
            direction = details.get("direction", "unknown")
            return f"Input: Wheel {direction.capitalize()}"
        elif event_type == "key":
            key = details.get("key", "unknown")
            return f"Input: Key '{key}'"
        else:
            return f"Input: {event_type}"


class WebRTCConnection:
    """Manages a WebRTC peer connection with video track."""

    def __init__(self, connection_id: str):
        self.connection_id = connection_id
        
        # Configure ICE servers with TURN
        ice_servers = []
        if TURN_EXTERNAL_IP:
            # Add TURN server (UDP)
            ice_servers.append(
                RTCIceServer(
                    urls=[f"turn:{TURN_EXTERNAL_IP}:{TURN_PORT}"],
                    username=TURN_USERNAME,
                    credential=TURN_PASSWORD
                )
            )
            # Add TURN server (TLS/TCP)
            ice_servers.append(
                RTCIceServer(
                    urls=[f"turns:{TURN_EXTERNAL_IP}:{TURN_TLS_PORT}"],
                    username=TURN_USERNAME,
                    credential=TURN_PASSWORD
                )
            )
        
        # Create RTCPeerConnection with TURN configuration
        config = RTCConfiguration(iceServers=ice_servers)
        self.pc = RTCPeerConnection(configuration=config)
        self.video_track = None
        self.data_channel = None
        self.input_events = []
        self._setup_connection()

    def _setup_connection(self):
        """Set up connection handlers."""
        self.pc.on("connectionstatechange", self._on_connection_state_change)
        self.pc.on("icecandidate", self._on_ice_candidate)
        self.pc.on("datachannel", self._on_data_channel)
    
    async def _add_video_track(self):
        """Add video track after remote description is set."""
        if self.video_track is None:
            self.video_track = CanvasVideoTrack(self)
            
            video_transceiver = None
            for transceiver in self.pc.getTransceivers():
                if transceiver.kind == "video":
                    video_transceiver = transceiver
                    break
            
            if video_transceiver:
                if video_transceiver.direction == "recvonly":
                    video_transceiver.direction = "sendrecv"
                
                if video_transceiver.sender:
                    video_transceiver.sender.replaceTrack(self.video_track)
                else:
                    self.pc.addTrack(self.video_track)
            else:
                self.pc.addTrack(self.video_track)
    
    def _on_connection_state_change(self):
        """Handle connection state changes."""
        state = self.pc.connectionState
        logger.info(f"[CONN] Connection state changed: {state} for {self.connection_id}")
        
        if state == "connected":
            logger.info(f"[CONN] Connection established for {self.connection_id}")
            if not self.video_track:
                logger.warning(f"[CONN] No video track found when connection established")
        elif state in ["failed", "closed", "disconnected"]:
            logger.warning(f"[CONN] Connection {state} for {self.connection_id}, cleaning up")
            if state == "failed":
                logger.error(f"[CONN] Connection failed - possible causes:")
                logger.error(f"[CONN]   1. Firewall blocking UDP/TCP ports")
                logger.error(f"[CONN]   2. NAT traversal issues (use TURN server)")
                logger.error(f"[CONN]   3. Network unreachable (Docker/VPN IPs)")
                if WSL_IP:
                    logger.error(f"[CONN]   Try accessing server at: http://{WSL_IP}:8002")
            asyncio.create_task(self._cleanup())
    
    def _on_ice_candidate(self, event):
        """Handle ICE candidate from server."""
        if event.candidate:
            candidate_str = str(event.candidate)
            # Log ICE candidates for debugging with more details
            candidate_type = getattr(event.candidate, 'type', 'unknown')
            candidate_ip = getattr(event.candidate, 'address', 'unknown')
            candidate_port = getattr(event.candidate, 'port', 'unknown')
            logger.info(f"[ICE] Server candidate: type={candidate_type}, ip={candidate_ip}, port={candidate_port}")
            
            # Warn about potentially unreachable candidates
            if candidate_ip.startswith('172.17.') or candidate_ip.startswith('172.28.'):
                logger.warning(f"[ICE] Docker network candidate may not be reachable: {candidate_ip}")
            elif candidate_ip.startswith('10.255.'):
                logger.warning(f"[ICE] VPN network candidate may not be reachable: {candidate_ip}")
            
            # Log if using WSL host IP
            if WSL_HOST_IP and WSL_HOST_IP in candidate_str:
                logger.info(f"[ICE] Using WSL host IP candidate: {candidate_str}")

    def _on_data_channel(self, channel):
        """Handle data channel creation from client."""
        self.data_channel = channel
        channel.on("message", self._on_data_channel_message)
        channel.on("close", self._on_data_channel_close)
        logger.info(f"[DC] Data channel opened: {channel.label} for {self.connection_id}")

    def _on_data_channel_message(self, message):
        """Handle message from data channel."""
        try:
            # In aiortc, message is the data directly (string or bytes)
            if isinstance(message, bytes):
                message_data = message.decode('utf-8')
            else:
                message_data = str(message)
            data = json.loads(message_data)
            event_type = data.get("event_type")
            details = data.get("details", {})
            self.add_input_event(event_type, details)
        except Exception as e:
            logger.exception("[DC] Error handling data channel message")

    def _on_data_channel_close(self):
        """Handle data channel close."""
        logger.info(f"[DC] Data channel closed for {self.connection_id}")
        self.data_channel = None

    async def _cleanup(self):
        """Clean up connection resources."""
        try:
            if self.data_channel:
                try:
                    self.data_channel.close()
                except Exception as e:
                    logger.error(f"[CLEANUP] Error closing data channel: {e}")
            
            if self.video_track:
                if hasattr(self.video_track, 'stop') and callable(self.video_track.stop):
                    result = self.video_track.stop()
                    if asyncio.iscoroutine(result):
                        await result
            
            if self.pc:
                await self.pc.close()
            
            if self.connection_id in active_connections:
                del active_connections[self.connection_id]
        except Exception as e:
            logger.exception("[CLEANUP] Error cleaning up connection")

    async def set_remote_description(self, sdp: str, type: str):
        """Set remote SDP description and add video track."""
        try:
            await self.pc.setRemoteDescription(
                RTCSessionDescription(sdp=sdp, type=type)
            )
            await self._add_video_track()
        except Exception as e:
            logger.exception("[SDP] Error setting remote description")
            raise

    async def create_answer(self) -> dict:
        """Create and return answer SDP."""
        try:
            for transceiver in self.pc.getTransceivers():
                if transceiver.kind == "video":
                    if transceiver.direction == "recvonly":
                        logger.warning(f"[SDP] Transceiver direction is recvonly, changing to sendrecv")
                        transceiver.direction = "sendrecv"
                    elif transceiver.direction == "inactive":
                        logger.warning(f"[SDP] Transceiver direction is inactive, changing to sendrecv")
                        transceiver.direction = "sendrecv"
            
            answer = await self.pc.createAnswer()
            await self.pc.setLocalDescription(answer)
            
            answer_type = getattr(answer, 'type', None) or "answer"
            answer_sdp = getattr(answer, 'sdp', None) or ""
            
            if not answer_sdp and self.pc.localDescription:
                answer_sdp = getattr(self.pc.localDescription, 'sdp', None) or ""
            
            if not answer_sdp:
                raise ValueError("Failed to get SDP from answer")
            
            return {
                "sdp": answer_sdp,
                "type": answer_type
            }
        except Exception as e:
            logger.exception("[SDP] Error creating answer")
            raise

    def add_input_event(self, event_type: str, details: dict):
        """Add input event to the list (keep last 5 events)."""
        event = {
            "type": event_type,
            "details": details,
            "timestamp": asyncio.get_event_loop().time()
        }
        self.input_events.append(event)
        if len(self.input_events) > 5:
            self.input_events.pop(0)

    async def add_ice_candidate(self, candidate_data: dict):
        """Add ICE candidate from client."""
        try:
            sdp_mid = candidate_data.get("sdpMid")
            sdp_mline_index = candidate_data.get("sdpMLineIndex")
            
            candidate_str = None
            if "candidate" in candidate_data:
                candidate_obj = candidate_data.get("candidate")
                if isinstance(candidate_obj, str):
                    candidate_str = candidate_obj
                elif isinstance(candidate_obj, dict):
                    candidate_str = candidate_obj.get("candidate", "")
                    if not sdp_mid:
                        sdp_mid = candidate_obj.get("sdpMid")
                    if sdp_mline_index is None:
                        sdp_mline_index = candidate_obj.get("sdpMLineIndex")
            
            if candidate_str:
                parts = candidate_str.split()
                if len(parts) >= 8 and parts[0].startswith("candidate:"):
                    foundation = parts[0].split(":")[1] if ":" in parts[0] else parts[1]
                    component = int(parts[1] if parts[0].startswith("candidate:") else parts[2])
                    protocol = parts[2] if parts[0].startswith("candidate:") else parts[3]
                    priority = int(parts[3] if parts[0].startswith("candidate:") else parts[4])
                    ip = parts[4] if parts[0].startswith("candidate:") else parts[5]
                    port = int(parts[5] if parts[0].startswith("candidate:") else parts[6])
                    
                    typ = "host"
                    for i, part in enumerate(parts):
                        if part == "typ" and i + 1 < len(parts):
                            typ = parts[i + 1]
                            break
                    
                    if not sdp_mid and sdp_mline_index is None:
                        logger.warning(f"[ICE] Missing sdpMid and sdpMLineIndex, using defaults")
                        sdp_mline_index = 0
                    
                    candidate = RTCIceCandidate(
                        component=component,
                        foundation=foundation,
                        ip=ip,
                        port=port,
                        priority=priority,
                        protocol=protocol.upper(),
                        type=typ,
                        sdpMLineIndex=sdp_mline_index,
                        sdpMid=sdp_mid
                    )
                    await self.pc.addIceCandidate(candidate)
                else:
                    logger.warning(f"[ICE] Could not parse candidate string: {candidate_str}")
            else:
                if not sdp_mid and sdp_mline_index is None:
                    logger.warning(f"[ICE] Missing sdpMid and sdpMLineIndex, using defaults")
                    sdp_mline_index = 0
                
                candidate = RTCIceCandidate(
                    component=candidate_data.get("component", 1),
                    foundation=candidate_data.get("foundation", ""),
                    ip=candidate_data.get("ip") or candidate_data.get("address", ""),
                    port=candidate_data.get("port", 0),
                    priority=candidate_data.get("priority", 0),
                    protocol=candidate_data.get("protocol", "udp").upper(),
                    type=candidate_data.get("type", "host"),
                    sdpMLineIndex=sdp_mline_index,
                    sdpMid=sdp_mid
                )
                await self.pc.addIceCandidate(candidate)
        except Exception as e:
            logger.exception("[ICE] Error adding ICE candidate")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan events."""
    logger.info("WebRTC server starting...")
    yield
    logger.info("WebRTC server shutting down...")
    for conn_id in list(active_connections.keys()):
        await active_connections[conn_id]._cleanup()


app = FastAPI(title="WebRTC Video Streaming", version="1.0.0", lifespan=lifespan)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def get_index():
    """Serve the main control interface."""
    return FileResponse("index.html")


@app.get("/webrtc/turn-config")
async def get_turn_config():
    """Get TURN server configuration for client."""
    return {
        "turnServerIp": TURN_EXTERNAL_IP or WSL_IP or "127.0.0.1",
        "turnUsername": TURN_USERNAME,
        "turnPassword": TURN_PASSWORD,
        "turnPort": TURN_PORT,
        "turnTlsPort": TURN_TLS_PORT
    }


@app.post("/webrtc/offer")
async def handle_offer(request: Request):
    """Handle WebRTC offer from client."""
    try:
        data = await request.json()
        connection_id = data.get("connection_id", f"conn_{len(active_connections)}")
        sdp = data.get("sdp")
        sdp_type = data.get("type")
        
        if not sdp or not sdp_type:
            logger.error("[API] Missing sdp or type in offer request")
            return {"error": "Missing sdp or type"}, 400
        
        if connection_id not in active_connections:
            active_connections[connection_id] = WebRTCConnection(connection_id)
        
        connection = active_connections[connection_id]
        await connection.set_remote_description(sdp, sdp_type)
        answer = await connection.create_answer()
        
        if not answer or not answer.get("sdp") or not answer.get("type"):
            logger.error("[API] Invalid answer created")
            return {"error": "Failed to create valid answer"}, 500
        
        return answer
        
    except Exception as e:
        logger.exception("[API] Error handling offer")
        return {"error": str(e)}, 500


@app.post("/webrtc/ice")
async def handle_ice(request: Request):
    """Handle ICE candidate from client."""
    try:
        data = await request.json()
        connection_id = data.get("connection_id")
        candidate = data.get("candidate")
        
        if not connection_id or not candidate:
            return {"error": "Missing connection_id or candidate"}, 400
        
        if connection_id in active_connections:
            await active_connections[connection_id].add_ice_candidate(data)
            return {"status": "ok"}
        else:
            logger.error(f"[API] Connection not found: {connection_id}")
            return {"error": "Connection not found"}, 404
            
    except Exception as e:
        logger.exception("[API] Error handling ICE candidate")
        return {"error": str(e)}, 500


if __name__ == "__main__":
    import uvicorn
    # Use app object directly when running as script (reload disabled)
    # For reload, run: uvicorn app_webrtc:app --host 127.0.0.1 --port 8002 --reload
    uvicorn.run(app, host="0.0.0.0", port=8002)
