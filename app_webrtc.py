import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from fractions import Fraction

import av
import cv2
import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCIceCandidate, VideoStreamTrack
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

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


class CanvasVideoTrack(VideoStreamTrack):
    """Video track that streams a black canvas with frame number painted at center."""

    def __init__(self, width: int = 400, height: int = 400, fps: int = 30):
        super().__init__()
        self.width = width
        self.height = height
        self.fps = fps
        self.frame_count = 0
        self.last_frame_time = None
        self.frame_interval = 1.0 / self.fps
        logger.info(f"CanvasVideoTrack initialized: {width}x{height} @ {fps}fps")
    
    async def stop(self):
        """Stop the track."""
        await super().stop()
        logger.info(f"CanvasVideoTrack stopped")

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
            
            (text_width, text_height), baseline = cv2.getTextSize(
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
            logger.exception(f"Error generating video frame: {e}")
            black_frame = av.VideoFrame.from_ndarray(
                np.zeros((self.height, self.width, 3), dtype=np.uint8),
                format='rgb24'
            )
            black_frame.pts = self.frame_count
            black_frame.time_base = Fraction(1, self.fps)
            self.frame_count += 1
            return black_frame


class WebRTCConnection:
    """Manages a WebRTC peer connection with video track."""

    def __init__(self, connection_id: str):
        self.connection_id = connection_id
        self.pc = RTCPeerConnection()
        self.video_track = None
        self._setup_connection()

    def _setup_connection(self):
        """Set up connection handlers."""
        self.pc.on("connectionstatechange", self._on_connection_state_change)
        self.pc.on("icecandidate", self._on_ice_candidate)
    
    async def _add_video_track(self):
        """Add video track after remote description is set."""
        if self.video_track is None:
            self.video_track = CanvasVideoTrack()
            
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
            asyncio.create_task(self._cleanup())
    
    def _on_ice_candidate(self, event):
        """Handle ICE candidate from server."""
        if event.candidate:
            logger.debug(f"ICE candidate generated for {self.connection_id}")

    async def _cleanup(self):
        """Clean up connection resources."""
        try:
            if self.video_track:
                try:
                    if hasattr(self.video_track, 'stop') and callable(self.video_track.stop):
                        result = self.video_track.stop()
                        if asyncio.iscoroutine(result):
                            await result
                except Exception as e:
                    logger.error(f"[CLEANUP] Error stopping video track: {e}")
            
            if self.pc:
                try:
                    await self.pc.close()
                except Exception as e:
                    logger.error(f"[CLEANUP] Error closing peer connection: {e}")
            
            if self.connection_id in active_connections:
                del active_connections[self.connection_id]
        except Exception as e:
            logger.exception(f"[CLEANUP] Error cleaning up connection: {e}")

    async def set_remote_description(self, sdp: str, type: str):
        """Set remote SDP description and add video track."""
        try:
            await self.pc.setRemoteDescription(
                RTCSessionDescription(sdp=sdp, type=type)
            )
            await self._add_video_track()
        except Exception as e:
            logger.exception(f"[SDP] Error setting remote description: {e}")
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
            
            if not answer_type or answer_type is None:
                answer_type = "answer"
            
            if not answer_sdp:
                raise ValueError("Failed to get SDP from answer")
            
            return {
                "sdp": answer_sdp,
                "type": answer_type
            }
        except Exception as e:
            logger.exception(f"[SDP] Error creating answer: {e}")
            raise

    async def add_ice_candidate(self, candidate_data: dict):
        """Add ICE candidate from client."""
        try:
            # Browser sends RTCIceCandidate object as dict with fields:
            # candidate (string), sdpMLineIndex, sdpMid
            # OR the candidate object itself with .candidate, .sdpMid, .sdpMLineIndex properties
            
            sdp_mid = candidate_data.get("sdpMid")
            sdp_mline_index = candidate_data.get("sdpMLineIndex")
            
            # Get candidate string - could be in "candidate" field or nested
            candidate_str = None
            if "candidate" in candidate_data:
                candidate_obj = candidate_data.get("candidate")
                if isinstance(candidate_obj, str):
                    candidate_str = candidate_obj
                elif isinstance(candidate_obj, dict):
                    # If candidate is a dict, extract string and properties
                    candidate_str = candidate_obj.get("candidate", "")
                    if not sdp_mid:
                        sdp_mid = candidate_obj.get("sdpMid")
                    if sdp_mline_index is None:
                        sdp_mline_index = candidate_obj.get("sdpMLineIndex")
            
            # If we have a candidate string, parse it
            if candidate_str:
                # Parse candidate string: "candidate:1989836338 1 udp 2113937151 793a8905-3fbc-41ca-a451-0f70479d11d1.local 53424 typ host generation 0 ufrag KJ8o network-cost 999"
                # Format: candidate:foundation component protocol priority ip port typ type [additional fields]
                parts = candidate_str.split()
                if len(parts) >= 8 and parts[0].startswith("candidate:"):
                    foundation = parts[0].split(":")[1] if ":" in parts[0] else parts[1]
                    component = int(parts[1] if parts[0].startswith("candidate:") else parts[2])
                    protocol = parts[2] if parts[0].startswith("candidate:") else parts[3]
                    priority = int(parts[3] if parts[0].startswith("candidate:") else parts[4])
                    ip = parts[4] if parts[0].startswith("candidate:") else parts[5]
                    port = int(parts[5] if parts[0].startswith("candidate:") else parts[6])
                    
                    # Find "typ" keyword to get type
                    typ = "host"
                    for i, part in enumerate(parts):
                        if part == "typ" and i + 1 < len(parts):
                            typ = parts[i + 1]
                            break
                    
                    # Ensure we have sdpMid or sdpMLineIndex
                    if not sdp_mid and sdp_mline_index is None:
                        logger.warning(f"[ICE] Missing sdpMid and sdpMLineIndex, using defaults")
                        sdp_mline_index = 0  # Default to 0 if not provided
                    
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
                    logger.debug(f"[ICE] Added ICE candidate: {ip}:{port} ({typ})")
                else:
                    logger.warning(f"[ICE] Could not parse candidate string: {candidate_str}")
            else:
                # Fallback: try to create from dict fields directly
                if not sdp_mid and sdp_mline_index is None:
                    logger.warning(f"[ICE] Missing sdpMid and sdpMLineIndex, using defaults")
                    sdp_mline_index = 0  # Default to 0 if not provided
                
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
                logger.debug(f"[ICE] Added ICE candidate from fallback")
        except Exception as e:
            logger.exception(f"[ICE] Error adding ICE candidate: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan events."""
    # Startup
    logger.info("WebRTC server starting...")
    yield
    # Shutdown
    logger.info("WebRTC server shutting down...")
    # Clean up all connections
    for conn_id in list(active_connections.keys()):
        await active_connections[conn_id]._cleanup()


app = FastAPI(title="WebRTC Video Streaming", version="1.0.0", lifespan=lifespan)


@app.get("/")
async def get_index():
    """Serve the main control interface."""
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>WebRTC Video Streaming</title>
        <style>
            body { font-family: Arial, sans-serif; margin: 20px; background: #f5f5f5; }
            #video { border: 2px solid #333; max-width: 100%; background: #000; display: block; margin: 20px auto; }
            .controls { margin: 20px 0; text-align: center; }
            button { padding: 12px 24px; margin: 5px; font-size: 16px; cursor: pointer; }
            #status { text-align: center; font-size: 18px; margin: 20px 0; }
            h1 { text-align: center; color: #333; }
        </style>
    </head>
    <body>
        <h1>WebRTC Video Streaming Test</h1>
        <div class="controls">
            <button onclick="connect()">Connect</button>
            <button onclick="disconnect()">Disconnect</button>
        </div>
        <video id="video" autoplay playsinline width="400" height="400"></video>
        <div id="status">Not connected</div>
        
        <script>
            let pc = null;
            const video = document.getElementById('video');
            const status = document.getElementById('status');
            const connectionId = 'conn_' + Date.now();
            
            async function connect() {
                try {
                    status.textContent = 'Connecting...';
                    
                    // Create peer connection
                    pc = new RTCPeerConnection({
                        iceServers: [{ urls: 'stun:stun.l.google.com:19302' }]
                    });
                    
                    // Handle incoming video track
                    pc.ontrack = (event) => {
                        video.srcObject = event.streams[0];
                        status.textContent = 'Connected - Video streaming';
                        console.log('Video track received');
                    };
                    
                    // Handle ICE candidates
                    pc.onicecandidate = async (event) => {
                        if (event.candidate) {
                            // Send candidate with all properties
                            await fetch('/webrtc/ice', {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({
                                    connection_id: connectionId,
                                    candidate: event.candidate.candidate,
                                    sdpMid: event.candidate.sdpMid,
                                    sdpMLineIndex: event.candidate.sdpMLineIndex
                                })
                            });
                        }
                    };
                    
                    // Create offer with video transceiver
                    // Add a dummy video track to ensure offer includes video
                    const canvas = document.createElement('canvas');
                    canvas.width = 1;
                    canvas.height = 1;
                    const stream = canvas.captureStream(30);
                    const videoTrack = stream.getVideoTracks()[0];
                    pc.addTrack(videoTrack);
                    
                    // Create offer
                    const offer = await pc.createOffer();
                    await pc.setLocalDescription(offer);
                    
                    // Send offer to server
                    const response = await fetch('/webrtc/offer', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            connection_id: connectionId,
                            sdp: offer.sdp,
                            type: offer.type
                        })
                    });
                    
                    const answer = await response.json();
                    
                    // Validate answer before using it
                    if (!answer || !answer.type || !answer.sdp) {
                        throw new Error('Invalid answer received from server');
                    }
                    
                    // Ensure type is a valid string
                    if (answer.type === null || answer.type === undefined) {
                        answer.type = 'answer';
                    }
                    
                    await pc.setRemoteDescription(new RTCSessionDescription(answer));
                    
                    status.textContent = 'Connected - Streaming video';
                    
                } catch (error) {
                    status.textContent = 'Error: ' + error.message;
                    console.error(error);
                }
            }
            
            function disconnect() {
                if (pc) {
                    pc.close();
                    pc = null;
                }
                if (video.srcObject) {
                    video.srcObject.getTracks().forEach(track => track.stop());
                    video.srcObject = null;
                }
                status.textContent = 'Disconnected';
            }
        </script>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)


@app.get("/webrtc/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy", "connections": len(active_connections)}


@app.post("/webrtc/offer")
async def handle_offer(request: Request):
    """Handle WebRTC offer from client."""
    try:
        logger.info(f"[API] Received offer request")
        data = await request.json()
        connection_id = data.get("connection_id", f"conn_{len(active_connections)}")
        sdp = data.get("sdp")
        sdp_type = data.get("type")
        
        logger.info(f"[API] Offer data: connection_id={connection_id}, type={sdp_type}, sdp_length={len(sdp) if sdp else 0}")
        
        if not sdp or not sdp_type:
            logger.error(f"[API] Missing sdp or type in offer request")
            return {"error": "Missing sdp or type"}, 400
        
        # Create or get existing connection
        if connection_id not in active_connections:
            active_connections[connection_id] = WebRTCConnection(connection_id)
            logger.info(f"[API] Created new WebRTC connection: {connection_id}, total_connections={len(active_connections)}")
        else:
            logger.info(f"[API] Using existing connection: {connection_id}")
        
        connection = active_connections[connection_id]
        
        # Set remote description and create answer
        logger.info(f"[API] Processing offer for connection {connection_id}")
        await connection.set_remote_description(sdp, sdp_type)
        answer = await connection.create_answer()
        
        # Validate answer before returning
        if not answer or not answer.get("sdp") or not answer.get("type"):
            logger.error(f"[API] Invalid answer created: {answer}")
            return {"error": "Failed to create valid answer"}, 500
        
        logger.info(f"[API] Successfully created answer for connection {connection_id}, answer_type={answer.get('type')}, answer_sdp_length={len(answer.get('sdp', ''))}")
        return answer
        
    except Exception as e:
        logger.exception(f"[API] Error handling offer: {e}")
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
            # Pass the entire data dict which contains candidate, sdpMid, sdpMLineIndex
            await active_connections[connection_id].add_ice_candidate(data)
            logger.info(f"[API] Added ICE candidate for connection {connection_id}")
            return {"status": "ok"}
        else:
            logger.error(f"[API] Connection not found: {connection_id}")
            return {"error": "Connection not found"}, 404
            
    except Exception as e:
        logger.exception(f"[API] Error handling ICE candidate: {e}")
        return {"error": str(e)}, 500


if __name__ == "__main__":
    import uvicorn
    # Use app object directly when running as script (reload disabled)
    # For reload, run: uvicorn app_webrtc:app --host 127.0.0.1 --port 8002 --reload
    uvicorn.run(app, host="127.0.0.1", port=8002, reload=False)
