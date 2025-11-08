import asyncio
import json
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
        # Only log first 10 frames to reduce spam
        if self.frame_count < 10:
            logger.info(f"[TRACK] recv() called - frame {self.frame_count}, track_id={id(self)}")
        
        # Calculate timing
        if self.last_frame_time is None:
            self.last_frame_time = asyncio.get_event_loop().time()
            logger.info(f"[TRACK] Starting frame generation - track_id={id(self)}, width={self.width}, height={self.height}, fps={self.fps}")
        
        try:
            # Create black canvas using OpenCV
            canvas = np.zeros((self.height, self.width, 3), dtype=np.uint8)
            
            # Fill with a light gray background to make it more visible
            canvas.fill(50)  # Dark gray background instead of pure black
            
            # Paint frame number at center - larger font for 400x400
            frame_text = f"Frame {self.frame_count}"
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 1.5  # Larger font for 400x400
            font_thickness = 3
            text_color = (255, 255, 255)  # White (BGR format in OpenCV)
            
            # Get text size to center it
            (text_width, text_height), baseline = cv2.getTextSize(
                frame_text, font, font_scale, font_thickness
            )
            text_x = (self.width - text_width) // 2
            text_y = (self.height + text_height) // 2
            
            # Draw text on canvas (OpenCV uses BGR)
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
            
            # Add colored rectangles and text to make it very visible
            # Green rectangle at top-left
            rect_color = (0, 255, 0)  # Green in BGR
            cv2.rectangle(canvas, (10, 10), (150, 60), rect_color, 2)
            cv2.putText(canvas, "WebRTC", (20, 40), font, 0.6, rect_color, 2, cv2.LINE_AA)
            
            # Blue rectangle at top-right
            blue_color = (255, 0, 0)  # Blue in BGR
            cv2.rectangle(canvas, (250, 10), (390, 60), blue_color, 2)
            cv2.putText(canvas, "LIVE", (280, 40), font, 0.6, blue_color, 2, cv2.LINE_AA)
            
            # Red rectangle at bottom-left
            red_color = (0, 0, 255)  # Red in BGR
            cv2.rectangle(canvas, (10, 340), (150, 390), red_color, 2)
            cv2.putText(canvas, "400x400", (20, 370), font, 0.5, red_color, 2, cv2.LINE_AA)
            
            # Yellow rectangle at bottom-right
            yellow_color = (0, 255, 255)  # Yellow in BGR
            cv2.rectangle(canvas, (250, 340), (390, 390), yellow_color, 2)
            fps_text = f"{self.fps} FPS"
            cv2.putText(canvas, fps_text, (260, 370), font, 0.5, yellow_color, 2, cv2.LINE_AA)
            
            # Draw a circle in the center
            center_x, center_y = self.width // 2, self.height // 2
            cv2.circle(canvas, (center_x, center_y), 30, (255, 255, 255), 2)
            
            # Draw grid lines to make it more visible
            line_color = (100, 100, 100)  # Gray
            # Horizontal line
            cv2.line(canvas, (0, center_y), (self.width, center_y), line_color, 1)
            # Vertical line
            cv2.line(canvas, (center_x, 0), (center_x, self.height), line_color, 1)
            
            # Convert BGR to RGB (OpenCV uses BGR, but av.VideoFrame needs RGB)
            canvas_rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
            
            # Create av.VideoFrame
            frame = av.VideoFrame.from_ndarray(canvas_rgb, format='rgb24')
            frame.pts = self.frame_count
            # Set time_base using Fraction (av.Rational doesn't exist, use Fraction instead)
            frame.time_base = Fraction(1, self.fps)
            
            self.frame_count += 1
            
            # Log every frame for first 10, then every 30 frames
            if self.frame_count <= 10 or self.frame_count % 30 == 0:
                logger.info(f"[TRACK] Generated frame {self.frame_count} - pts={frame.pts}, time_base={frame.time_base}, shape={canvas_rgb.shape}, track_id={id(self)}")
            
            # Control frame rate
            current_time = asyncio.get_event_loop().time()
            elapsed = current_time - self.last_frame_time
            if elapsed < self.frame_interval:
                await asyncio.sleep(self.frame_interval - elapsed)
            self.last_frame_time = asyncio.get_event_loop().time()
            
            return frame
            
        except Exception as e:
            logger.error(f"Error generating video frame: {e}")
            import traceback
            traceback.print_exc()
            # Return a black frame on error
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
        logger.info(f"[CONN] Initializing WebRTCConnection: {connection_id}, pc_id={id(self.pc)}")
        self._setup_connection()

    def _setup_connection(self):
        """Set up connection handlers (track will be added after remote description)."""
        logger.info(f"[CONN] Setting up connection handlers for {self.connection_id}")
        # Don't add track yet - wait until we see the offer
        # Handle connection state changes
        self.pc.on("connectionstatechange", self._on_connection_state_change)
        logger.info(f"[CONN] Registered connectionstatechange handler for {self.connection_id}")
        
        # Handle ICE candidates from server
        self.pc.on("icecandidate", self._on_ice_candidate)
        logger.info(f"[CONN] Registered icecandidate handler for {self.connection_id}")
    
    async def _add_video_track(self):
        """Add video track after remote description is set."""
        logger.info(f"[CONN] _add_video_track() called for {self.connection_id}")
        
        # Log all transceivers before adding track
        all_transceivers = list(self.pc.getTransceivers())
        logger.info(f"[CONN] Current transceivers count: {len(all_transceivers)}")
        for idx, transceiver in enumerate(all_transceivers):
            logger.info(f"[CONN] Transceiver {idx}: kind={transceiver.kind}, direction={transceiver.direction}, "
                       f"sender={transceiver.sender is not None}, receiver={transceiver.receiver is not None}, "
                       f"sender_track={transceiver.sender.track if transceiver.sender else None}, "
                       f"receiver_track={transceiver.receiver.track if transceiver.receiver else None}")
        
        if self.video_track is None:
            self.video_track = CanvasVideoTrack()
            logger.info(f"[CONN] Created video track: {self.video_track}, track_id={id(self.video_track)}")
            
            # Check if offer has video transceiver
            video_transceiver = None
            for transceiver in self.pc.getTransceivers():
                if transceiver.kind == "video":
                    video_transceiver = transceiver
                    logger.info(f"[CONN] Found video transceiver: direction={transceiver.direction}, "
                               f"sender={transceiver.sender is not None}, "
                               f"sender_track={transceiver.sender.track if transceiver.sender else None}")
                    break
            
            if video_transceiver:
                # Offer includes video - replace the client's dummy track with ours
                logger.info(f"[CONN] Current transceiver direction: {video_transceiver.direction}")
                
                # Set transceiver direction to sendrecv or sendonly to enable sending
                # The direction needs to be set BEFORE replacing the track
                if video_transceiver.direction == "recvonly":
                    logger.info(f"[CONN] Changing transceiver direction from recvonly to sendrecv")
                    video_transceiver.direction = "sendrecv"
                    logger.info(f"[CONN] Transceiver direction changed to: {video_transceiver.direction}")
                
                if video_transceiver.sender:
                    old_track = video_transceiver.sender.track
                    logger.info(f"[CONN] Replacing track on sender - Old track: {old_track}, New track: {self.video_track}")
                    video_transceiver.sender.replaceTrack(self.video_track)
                    logger.info(f"[CONN] Track replaced successfully. New sender track: {video_transceiver.sender.track}")
                    logger.info(f"[CONN] Transceiver direction after replace: {video_transceiver.direction}")
                else:
                    # No sender yet, add track which will create sender
                    logger.info(f"[CONN] No sender found, adding track to create sender")
                    self.pc.addTrack(self.video_track)
                    logger.info(f"[CONN] Track added via addTrack()")
                
                # Track will start automatically when added to peer connection
                logger.info(f"[CONN] Video track added/replaced, should start automatically")
                
                # Start periodic frame generation immediately (don't wait for connected state)
                logger.info(f"[CONN] Starting periodic frame generation immediately")
                asyncio.create_task(self._periodic_frame_generation())
            else:
                # Offer doesn't include video - add track which will create a transceiver
                logger.info(f"[CONN] No video transceiver found, adding track to create new transceiver")
                self.pc.addTrack(self.video_track)
                logger.info(f"[CONN] Track added via addTrack() to create transceiver")
                
                # Start periodic frame generation immediately
                logger.info(f"[CONN] Starting periodic frame generation immediately")
                asyncio.create_task(self._periodic_frame_generation())
        
        # Log all transceivers after adding track
        all_transceivers_after = list(self.pc.getTransceivers())
        logger.info(f"[CONN] Transceivers after adding track: {len(all_transceivers_after)}")
        for idx, transceiver in enumerate(all_transceivers_after):
            logger.info(f"[CONN] Transceiver {idx} after: kind={transceiver.kind}, direction={transceiver.direction}, "
                       f"sender={transceiver.sender is not None}, receiver={transceiver.receiver is not None}, "
                       f"sender_track={transceiver.sender.track if transceiver.sender else None}, "
                       f"sender_track_id={id(transceiver.sender.track) if transceiver.sender and transceiver.sender.track else None}, "
                       f"receiver_track={transceiver.receiver.track if transceiver.receiver else None}")
    
    def _on_connection_state_change(self):
        """Handle connection state changes."""
        state = self.pc.connectionState
        logger.info(f"[CONN] Connection state changed: {state} for {self.connection_id}, pc_id={id(self.pc)}")
        
        # Log ICE connection state as well
        ice_state = getattr(self.pc, 'iceConnectionState', 'unknown')
        logger.info(f"[CONN] ICE connection state: {ice_state} for {self.connection_id}")
        
        if state == "connected":
            logger.info(f"[CONN] Connection established for {self.connection_id}")
            # Connection established - verify track is ready
            if self.video_track:
                logger.info(f"[CONN] Video track exists: {self.video_track}, track_id={id(self.video_track)}")
            else:
                logger.warning(f"[CONN] WARNING: No video track found when connection established!")
            
            # Log all transceivers in detail
            all_transceivers = list(self.pc.getTransceivers())
            logger.info(f"[CONN] Total transceivers when connected: {len(all_transceivers)}")
            for idx, transceiver in enumerate(all_transceivers):
                logger.info(f"[CONN] Transceiver {idx} when connected: kind={transceiver.kind}, direction={transceiver.direction}, "
                           f"sender={transceiver.sender is not None}, receiver={transceiver.receiver is not None}")
                if transceiver.kind == "video":
                    if transceiver.sender:
                        sender_track = transceiver.sender.track
                        logger.info(f"[CONN] Video sender track: {sender_track}, track_id={id(sender_track) if sender_track else None}, "
                                   f"matches our track: {sender_track == self.video_track if sender_track else False}")
                    if transceiver.receiver:
                        receiver_track = transceiver.receiver.track
                        logger.info(f"[CONN] Video receiver track: {receiver_track}, track_id={id(receiver_track) if receiver_track else None}")
            
            # Try to manually trigger a frame to test
            if self.video_track:
                logger.info(f"[CONN] Attempting to manually trigger frame generation test")
                asyncio.create_task(self._test_frame_generation())
                
                # Also start a periodic frame generation task
                logger.info(f"[CONN] Starting periodic frame generation task")
                asyncio.create_task(self._periodic_frame_generation())
        elif state in ["failed", "closed", "disconnected"]:
            logger.warning(f"[CONN] Connection {state} for {self.connection_id}, cleaning up")
            # Clean up connection
            asyncio.create_task(self._cleanup())
    
    async def _test_frame_generation(self):
        """Test if frame generation works by manually calling recv once."""
        try:
            if self.video_track:
                logger.info(f"[TEST] Testing frame generation by calling recv() manually on track_id={id(self.video_track)}")
                frame = await self.video_track.recv()
                logger.info(f"[TEST] Successfully generated test frame: pts={frame.pts}, time_base={frame.time_base}, "
                           f"width={frame.width}, height={frame.height}, format={frame.format}")
            else:
                logger.error(f"[TEST] ERROR: No video track available for testing!")
        except Exception as e:
            logger.error(f"[TEST] Error testing frame generation: {e}")
            import traceback
            traceback.print_exc()
    
    async def _periodic_frame_generation(self):
        """Periodically call recv() to generate frames."""
        try:
            if not self.video_track:
                logger.error(f"[PERIODIC] No video track available")
                return
            
            logger.info(f"[PERIODIC] Starting periodic frame generation for track_id={id(self.video_track)}, "
                       f"current_connection_state={self.pc.connectionState}")
            frame_count = 0
            max_frames = 10000  # Increased limit
            frame_interval = 1.0 / 30.0  # 30 FPS
            last_state_log = 0
            
            while frame_count < max_frames:
                # Check connection state
                state = self.pc.connectionState
                ice_state = getattr(self.pc, 'iceConnectionState', 'unknown')
                
                # Log state changes
                if frame_count - last_state_log > 100:
                    logger.info(f"[PERIODIC] Frame {frame_count}: connection_state={state}, ice_state={ice_state}")
                    last_state_log = frame_count
                
                if state in ["closed", "failed", "disconnected"]:
                    logger.info(f"[PERIODIC] Connection {state}, stopping frame generation")
                    break
                
                try:
                    # Call recv() to generate a frame - this is what aiortc will call automatically
                    # We're just pre-generating frames so they're ready when connection is established
                    frame = await self.video_track.recv()
                    frame_count += 1
                    
                    # Only log first 10 frames and every 100 frames to reduce log spam
                    if frame_count <= 10 or frame_count % 100 == 0:
                        logger.info(f"[PERIODIC] Generated frame {frame_count}: pts={frame.pts}, "
                                   f"width={frame.width}, height={frame.height}, "
                                   f"connection_state={state}, ice_state={ice_state}")
                    
                    # Control frame rate (30 FPS)
                    await asyncio.sleep(frame_interval)
                    
                except Exception as e:
                    logger.error(f"[PERIODIC] Error generating frame {frame_count}: {e}")
                    import traceback
                    traceback.print_exc()
                    await asyncio.sleep(0.1)
                    
            logger.info(f"[PERIODIC] Stopping periodic frame generation. Generated {frame_count} frames, "
                       f"final_connection_state={self.pc.connectionState}, "
                       f"final_ice_state={getattr(self.pc, 'iceConnectionState', 'unknown')}")
        except Exception as e:
            logger.error(f"[PERIODIC] Error in periodic frame generation: {e}")
            import traceback
            traceback.print_exc()
    
    def _on_ice_candidate(self, event):
        """Handle ICE candidate from server."""
        if event.candidate:
            logger.info(f"ICE candidate generated for {self.connection_id}")
            # ICE candidates are handled automatically by aiortc

    async def _cleanup(self):
        """Clean up connection resources."""
        try:
            logger.info(f"[CLEANUP] Starting cleanup for connection {self.connection_id}")
            if self.video_track:
                try:
                    # Check if stop method exists and is callable
                    if hasattr(self.video_track, 'stop') and callable(self.video_track.stop):
                        result = self.video_track.stop()
                        # Only await if it's a coroutine
                        if asyncio.iscoroutine(result):
                            await result
                    logger.info(f"[CLEANUP] Video track stopped for {self.connection_id}")
                except Exception as e:
                    logger.error(f"[CLEANUP] Error stopping video track: {e}")
            
            if self.pc:
                try:
                    await self.pc.close()
                    logger.info(f"[CLEANUP] Peer connection closed for {self.connection_id}")
                except Exception as e:
                    logger.error(f"[CLEANUP] Error closing peer connection: {e}")
            
            if self.connection_id in active_connections:
                del active_connections[self.connection_id]
                logger.info(f"[CLEANUP] Removed connection from active_connections: {self.connection_id}")
            
            logger.info(f"[CLEANUP] Cleanup completed for connection {self.connection_id}")
        except Exception as e:
            logger.error(f"[CLEANUP] Error cleaning up connection: {e}")
            import traceback
            traceback.print_exc()

    async def set_remote_description(self, sdp: str, type: str):
        """Set remote SDP description and add video track."""
        try:
            logger.info(f"[SDP] Setting remote description: type={type}, sdp_length={len(sdp)}, connection_id={self.connection_id}")
            
            # Log transceivers before setting remote description
            transceivers_before = list(self.pc.getTransceivers())
            logger.info(f"[SDP] Transceivers before setRemoteDescription: {len(transceivers_before)}")
            
            await self.pc.setRemoteDescription(
                RTCSessionDescription(sdp=sdp, type=type)
            )
            logger.info(f"[SDP] Remote description set successfully")
            
            # Log transceivers after setting remote description
            transceivers_after = list(self.pc.getTransceivers())
            logger.info(f"[SDP] Transceivers after setRemoteDescription: {len(transceivers_after)}")
            for idx, transceiver in enumerate(transceivers_after):
                logger.info(f"[SDP] Transceiver {idx}: kind={transceiver.kind}, direction={transceiver.direction}, "
                           f"sender={transceiver.sender is not None}, receiver={transceiver.receiver is not None}")
            
            # Add video track AFTER setting remote description
            await self._add_video_track()
            
            # Log transceiver direction after adding track
            for transceiver in self.pc.getTransceivers():
                if transceiver.kind == "video":
                    logger.info(f"[SDP] Video transceiver final state: direction={transceiver.direction}, "
                               f"sender={transceiver.sender is not None}, "
                               f"sender_track={transceiver.sender.track if transceiver.sender else None}, "
                               f"sender_track_id={id(transceiver.sender.track) if transceiver.sender and transceiver.sender.track else None}")
        except Exception as e:
            logger.error(f"[SDP] Error setting remote description: {e}")
            import traceback
            traceback.print_exc()
            raise

    async def create_answer(self) -> dict:
        """Create and return answer SDP."""
        try:
            logger.info(f"[SDP] Creating answer for connection {self.connection_id}")
            
            # Log transceivers before creating answer
            transceivers_before = list(self.pc.getTransceivers())
            logger.info(f"[SDP] Transceivers before createAnswer: {len(transceivers_before)}")
            for idx, transceiver in enumerate(transceivers_before):
                if transceiver.kind == "video":
                    logger.info(f"[SDP] Video transceiver {idx} before answer: direction={transceiver.direction}, "
                               f"sender_track={transceiver.sender.track if transceiver.sender else None}")
                    
                    # CRITICAL: Ensure transceiver direction allows sending
                    # If direction is recvonly, change it to sendrecv to enable sending
                    if transceiver.direction == "recvonly":
                        logger.warning(f"[SDP] WARNING: Transceiver direction is recvonly, changing to sendrecv to enable sending")
                        transceiver.direction = "sendrecv"
                        logger.info(f"[SDP] Transceiver direction changed to: {transceiver.direction}")
                    elif transceiver.direction == "inactive":
                        logger.warning(f"[SDP] WARNING: Transceiver direction is inactive, changing to sendrecv")
                        transceiver.direction = "sendrecv"
                        logger.info(f"[SDP] Transceiver direction changed to: {transceiver.direction}")
            
            # Create answer after remote description is set
            answer = await self.pc.createAnswer()
            logger.info(f"[SDP] Answer created, setting local description")
            await self.pc.setLocalDescription(answer)
            logger.info(f"[SDP] Local description set")
            
            # The answer is an RTCSessionDescription object
            # Access type and sdp directly from the answer object
            answer_type = getattr(answer, 'type', None) or "answer"
            answer_sdp = getattr(answer, 'sdp', None) or ""
            
            # If answer object doesn't have the properties, try localDescription
            if not answer_sdp and self.pc.localDescription:
                answer_sdp = getattr(self.pc.localDescription, 'sdp', None) or ""
            
            # Ensure type is always a valid string
            if not answer_type or answer_type is None:
                answer_type = "answer"
            
            # Ensure we have valid SDP
            if not answer_sdp:
                raise ValueError("Failed to get SDP from answer")
            
            logger.info(f"[SDP] Created answer: type={answer_type}, sdp_length={len(answer_sdp)}")
            
            # Log transceivers after creating answer
            transceivers_after = list(self.pc.getTransceivers())
            logger.info(f"[SDP] Transceivers after createAnswer: {len(transceivers_after)}")
            for idx, transceiver in enumerate(transceivers_after):
                if transceiver.kind == "video":
                    logger.info(f"[SDP] Video transceiver {idx} after answer: direction={transceiver.direction}, "
                               f"sender_track={transceiver.sender.track if transceiver.sender else None}, "
                               f"sender_track_id={id(transceiver.sender.track) if transceiver.sender and transceiver.sender.track else None}")
            
            return {
                "sdp": answer_sdp,
                "type": answer_type
            }
        except Exception as e:
            logger.error(f"[SDP] Error creating answer: {e}")
            import traceback
            traceback.print_exc()
            raise

    async def add_ice_candidate(self, candidate_data: dict):
        """Add ICE candidate from client."""
        try:
            # Browser sends RTCIceCandidate object as dict with fields:
            # candidate (string), sdpMLineIndex, sdpMid
            # OR the candidate object itself with .candidate, .sdpMid, .sdpMLineIndex properties
            
            # Get sdpMid and sdpMLineIndex from the top level first
            sdp_mid = candidate_data.get("sdpMid") or candidate_data.get("sdpMid")
            sdp_mline_index = candidate_data.get("sdpMLineIndex") or candidate_data.get("sdpMLineIndex")
            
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
                    logger.info(f"[ICE] Added ICE candidate: {ip}:{port} ({typ}), sdpMid={sdp_mid}, sdpMLineIndex={sdp_mline_index}")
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
                logger.info(f"[ICE] Added ICE candidate from fallback: sdpMid={sdp_mid}, sdpMLineIndex={sdp_mline_index}")
        except Exception as e:
            logger.error(f"[ICE] Error adding ICE candidate: {e}")
            import traceback
            traceback.print_exc()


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
        logger.error(f"[API] Error handling offer: {e}")
        import traceback
        traceback.print_exc()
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
        logger.error(f"[API] Error handling ICE candidate: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500


if __name__ == "__main__":
    import uvicorn
    # Use app object directly when running as script (reload disabled)
    # For reload, run: uvicorn app_webrtc:app --host 127.0.0.1 --port 8002 --reload
    uvicorn.run(app, host="127.0.0.1", port=8002, reload=False)
