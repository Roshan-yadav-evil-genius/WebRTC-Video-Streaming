let pc = null;
let dataChannel = null;
const video = document.getElementById('video');
const status = document.getElementById('status');
const connectionId = 'conn_' + Date.now();

async function connect() {
    try {
        status.textContent = 'Connecting...';
        
        // Get TURN server configuration from server
        let turnConfig;
        try {
            const configResponse = await fetch('/webrtc/turn-config');
            turnConfig = await configResponse.json();
        } catch (error) {
            console.warn('Failed to get TURN config from server, using defaults:', error);
            // Fallback to using hostname
            turnConfig = {
                turnServerIp: window.location.hostname,
                turnUsername: 'webrtc',
                turnPassword: 'webrtc123',
                turnPort: 3478,
                turnTlsPort: 5349
            };
        }
        
        pc = new RTCPeerConnection({
            iceServers: [
                // STUN server (optional, for NAT discovery)
                { urls: 'stun:stun.l.google.com:19302' },
                // TURN server (UDP)
                { 
                    urls: `turn:${turnConfig.turnServerIp}:${turnConfig.turnPort}`,
                    username: turnConfig.turnUsername,
                    credential: turnConfig.turnPassword
                },
                // TURN server (TLS/TCP)
                { 
                    urls: `turns:${turnConfig.turnServerIp}:${turnConfig.turnTlsPort}`,
                    username: turnConfig.turnUsername,
                    credential: turnConfig.turnPassword
                }
            ],
            iceCandidatePoolSize: 0
        });
        
        pc.ontrack = (event) => {
            video.srcObject = event.streams[0];
            status.textContent = 'Connected - Video streaming';
        };
        
        // Log connection state changes for debugging
        pc.onconnectionstatechange = () => {
            console.log('Connection state:', pc.connectionState);
            if (pc.connectionState === 'failed') {
                status.textContent = 'Connection failed - Check console for details';
            }
        };
        
        // Log ICE connection state changes
        pc.oniceconnectionstatechange = () => {
            console.log('ICE connection state:', pc.iceConnectionState);
        };
        
        pc.onicecandidate = async (event) => {
            if (event.candidate) {
                // Log candidate for debugging
                console.log('ICE candidate:', event.candidate);
                
                // Filter out candidates that might not be reachable
                // Prefer host candidates, then srflx (server reflexive), then relay
                const candidate = event.candidate.candidate;
                const candidateType = event.candidate.type;
                
                // Log candidate type for debugging
                console.log(`Candidate type: ${candidateType}, IP: ${event.candidate.address}`);
                
                // Send all candidates to server (server will handle filtering if needed)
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
            } else {
                console.log('ICE gathering complete');
            }
        };
        
        // Create data channel before creating offer
        dataChannel = pc.createDataChannel("input", {
            ordered: true
        });
        
        dataChannel.onopen = () => {
            console.log('Data channel opened');
            status.textContent = 'Connected - Video streaming (Data channel ready)';
            // Setup input event handlers after data channel opens
            setupInputHandlers();
        };
        
        dataChannel.onclose = () => {
            console.log('Data channel closed');
        };
        
        dataChannel.onerror = (error) => {
            console.error('Data channel error:', error);
        };
        
        const canvas = document.createElement('canvas');
        canvas.width = 1;
        canvas.height = 1;
        const stream = canvas.captureStream(30);
        const videoTrack = stream.getVideoTracks()[0];
        pc.addTrack(videoTrack);
        
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        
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
        
        if (!answer || !answer.type || !answer.sdp) {
            throw new Error('Invalid answer received from server');
        }
        
        await pc.setRemoteDescription(new RTCSessionDescription(answer));
        status.textContent = 'Connected - Waiting for data channel...';
        
    } catch (error) {
        status.textContent = 'Error: ' + error.message;
        console.error(error);
    }
}

function sendInputEvent(event_type, details) {
    if (dataChannel && dataChannel.readyState === 'open') {
        try {
            dataChannel.send(JSON.stringify({
                event_type: event_type,
                details: details
            }));
        } catch (error) {
            console.error('Error sending input event via data channel:', error);
        }
    } else {
        console.warn('Data channel not open, cannot send input event');
    }
}

function setupInputHandlers() {
    // Mouse click handler (left click)
    video.addEventListener('click', (event) => {
        const rect = video.getBoundingClientRect();
        const x = Math.round(event.clientX - rect.left);
        const y = Math.round(event.clientY - rect.top);
        sendInputEvent('click', {
            button: 'left',
            x: x,
            y: y
        });
    });
    
    // Right click handler
    video.addEventListener('contextmenu', (event) => {
        event.preventDefault();
        const rect = video.getBoundingClientRect();
        const x = Math.round(event.clientX - rect.left);
        const y = Math.round(event.clientY - rect.top);
        sendInputEvent('click', {
            button: 'right',
            x: x,
            y: y
        });
    });
    
    // Middle click handler
    video.addEventListener('auxclick', (event) => {
        if (event.button === 1) {
            const rect = video.getBoundingClientRect();
            const x = Math.round(event.clientX - rect.left);
            const y = Math.round(event.clientY - rect.top);
            sendInputEvent('click', {
                button: 'middle',
                x: x,
                y: y
            });
        }
    });
    
    // Wheel handler
    video.addEventListener('wheel', (event) => {
        event.preventDefault();
        const direction = event.deltaY > 0 ? 'down' : 'up';
        sendInputEvent('wheel', {
            direction: direction,
            deltaY: event.deltaY
        });
    });
    
    // Keyboard handler
    document.addEventListener('keydown', (event) => {
        // Only capture if video is focused or if it's a visible key
        if (document.activeElement === video || !event.ctrlKey && !event.altKey && !event.metaKey) {
            sendInputEvent('key', {
                key: event.key,
                code: event.code
            });
        }
    });
}

function disconnect() {
    if (dataChannel) {
        dataChannel.close();
        dataChannel = null;
    }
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

