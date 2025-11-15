# WebRTC Video Streaming

A real-time video streaming application built with WebRTC that enables low-latency video communication between a server and web clients. The project demonstrates server-side video generation and streaming using Python's aiortc library with a FastAPI backend.

![Demo](demo.png)

## Overview

This application creates a WebRTC-based video streaming system where the server generates video content (a canvas with frame numbers) and streams it to connected web clients in real-time. The system uses TURN servers for NAT traversal, ensuring connectivity even in complex network environments.

## Features

- **Real-time Video Streaming**: Low-latency video streaming using WebRTC protocol
- **Server-Side Video Generation**: Dynamic video frame generation with customizable canvas
- **TURN Server Integration**: Automatic NAT traversal support for reliable connections
- **Web-Based Interface**: Simple HTML/JavaScript client for easy access
- **Connection Management**: Multiple concurrent WebRTC peer connections
- **Input Event Handling**: Support for receiving and processing client input events
- **Cross-Platform Support**: Works on Linux, Windows (WSL), and other platforms

## Project Architecture

### How It Works

1. **Server Component** (`app_webrtc.py`):
   - FastAPI backend that handles WebRTC signaling
   - Generates video frames using OpenCV and PyAV
   - Manages RTCPeerConnection instances for each client
   - Provides REST API endpoints for WebRTC offer/answer exchange

2. **Client Component** (`index.html` + `static/app.js`):
   - Web-based interface that connects to the server
   - Establishes WebRTC peer connection using browser APIs
   - Receives and displays video stream from server
   - Sends input events (clicks, keyboard) back to server

3. **WebRTC Connection Flow**:
   ```
   Client → Offer → Server
   Server → Answer → Client
   Server ↔ ICE Candidates ↔ Client
   Server → Video Stream → Client
   Client → Input Events → Server
   ```

4. **Video Generation**:
   - Server creates a black canvas with frame numbers
   - Frames are generated at configurable FPS (default: 30fps)
   - Each frame includes connection metadata and input event information
   - Frames are encoded and transmitted via WebRTC

### Technologies Used

- **FastAPI**: Modern Python web framework for API endpoints
- **aiortc**: Python implementation of WebRTC for server-side peer connections
- **OpenCV (cv2)**: Image processing and canvas generation
- **PyAV (av)**: Video frame encoding and format conversion
- **NumPy**: Array operations for image manipulation
- **Coturn**: TURN/STUN server for NAT traversal

## TURN Server Configuration

This project requires a TURN server to handle NAT traversal and ensure reliable WebRTC connections. 

To set up your own TURN server, please follow this tutorial:
- **YouTube Tutorial**: https://youtu.be/eZ9Jrxy6NVM?si=mcTE7XEaUE21fLpd

The project includes a `turnserver.conf` configuration file that shows the TURN server settings used in this implementation. You can review this file to understand the configuration requirements.

## Installation & Setup

### Prerequisites

- Python 3.8 or higher
- Coturn TURN server (see TURN Server Configuration section above)
- pip package manager

### Installation Steps

1. **Clone or navigate to the project directory**

2. **Install Python dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

3. **Ensure TURN server is running**:
   - Set up Coturn following the YouTube tutorial
   - Configure it according to your network setup
   - Verify the TURN server is accessible

4. **Run the application**:
   ```bash
   uvicorn app_webrtc:app --host 0.0.0.0 --port 8000 --reload
   ```

   Or using the alternative port:
   ```bash
   uvicorn app_webrtc:app --host 0.0.0.0 --port 8002 --reload
   ```

5. **Access the web interface**:
   - Open your browser and navigate to `http://localhost:8000` (or the port you specified)
   - If running in WSL, use the WSL IP address shown in the console logs

## Usage

1. **Start the Server**:
   - Run the FastAPI application using uvicorn
   - Check console logs for TURN server configuration and access URLs

2. **Connect from Browser**:
   - Open the web interface in your browser
   - Click the "Connect" button to establish a WebRTC connection
   - Wait for the connection to be established (status will update)

3. **View Video Stream**:
   - Once connected, you should see the video stream in the video element
   - The stream shows a black canvas with frame numbers and connection information
   - Input events from the client are displayed on the video frames

4. **Disconnect**:
   - Click the "Disconnect" button to close the WebRTC connection
   - The server will clean up the connection resources

### Expected Behavior

- Connection status updates in real-time
- Video stream displays server-generated frames
- Frame numbers increment continuously
- Connection metadata visible on video frames
- Smooth video playback at configured FPS

## Project Structure

```
WebrtcStreaming/
├── app_webrtc.py          # Main FastAPI application and WebRTC logic
├── index.html             # Web interface HTML
├── static/
│   └── app.js            # Client-side WebRTC JavaScript code
├── turnserver.conf        # TURN server configuration reference
├── requirements.txt       # Python dependencies
└── README.md             # This file
```

### Key Files

- **`app_webrtc.py`**: 
  - FastAPI application with WebRTC endpoints
  - `WebRTCConnection` class for managing peer connections
  - `CanvasVideoTrack` class for video frame generation
  - REST API endpoints: `/webrtc/offer`, `/webrtc/answer`, `/webrtc/turn-config`

- **`index.html`**: 
  - Simple web interface with video element and control buttons
  - Minimal styling for clean presentation

- **`static/app.js`**: 
  - WebRTC client implementation
  - Handles peer connection, offer/answer exchange
  - Manages video stream display and connection state

- **`turnserver.conf`**: 
  - Coturn TURN server configuration file
  - Reference for TURN server setup
  - Contains authentication and network settings

## Configuration

The application automatically detects network configuration:
- WSL IP addresses (if running in WSL)
- External IP address for TURN server
- TURN server credentials (username: `webrtc`, password: `webrtc123`)

Default ports:
- Application: 8000 or 8002
- TURN UDP/TCP: 3478
- TURN TLS: 5349

## Notes

- The application supports multiple concurrent connections
- Each connection generates its own video track
- Video frames include connection metadata and input event information
- The system automatically handles connection cleanup on disconnect
- WSL-specific IP detection is included for development environments

