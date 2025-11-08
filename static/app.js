let pc = null;
const video = document.getElementById('video');
const status = document.getElementById('status');
const connectionId = 'conn_' + Date.now();

async function connect() {
    try {
        status.textContent = 'Connecting...';
        
        pc = new RTCPeerConnection({
            iceServers: [{ urls: 'stun:stun.l.google.com:19302' }]
        });
        
        pc.ontrack = (event) => {
            video.srcObject = event.streams[0];
            status.textContent = 'Connected - Video streaming';
        };
        
        pc.onicecandidate = async (event) => {
            if (event.candidate) {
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

