"use client"
import { useEffect, useRef, useState, MouseEvent, WheelEvent, KeyboardEvent, TouchEvent } from 'react'
import { useRouter } from 'next/navigation'
import toast from 'react-hot-toast'
import ConnectingScreen from '../Components/ConnectingScreen'

const MAX_RECONNECT_ATTEMPTS = 5;
const RECONNECT_DELAY_MS = 2000;

export default function StreamViewer() {
    const router = useRouter()
    const [wsServerUrl, setWsServerUrl] = useState<string>('')
    const [streamToken, setStreamToken] = useState<string>('')

    const [status, setStatus] = useState<"connecting" | "connected" | "reconnecting" | "success" | "error" | "disconnected">("connecting");
    const [termsAccepted, setTermsAccepted] = useState<boolean>(false);
    const [dimensions, setDimensions] = useState<{ width: number; height: number } | null>(null);
    const canvasRef = useRef<HTMLCanvasElement | null>(null);
    const wsRef = useRef<WebSocket | null>(null);
    const reconnectAttemptsRef = useRef<number>(0);
    const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const isIntentionalCloseRef = useRef<boolean>(false);

    // Mobile keyboard input capturing
    const inputRef = useRef<HTMLInputElement | null>(null);
    const [hasFrame, setHasFrame] = useState<boolean>(false);
    const hasFrameRef = useRef<boolean>(false);
    const pixelRatio = typeof window !== 'undefined' ? Math.min(window.devicePixelRatio || 1, 3) : 1;
    const [inputValue, setInputValue] = useState<string>(" ");

    // Touch gesture tracking
    const touchStartRef = useRef<{ x: number; y: number; time: number } | null>(null);
    const lastTouchRef = useRef<{ x: number; y: number } | null>(null);
    const hasMovedRef = useRef<boolean>(false);

    useEffect(() => {
        const width = window.innerWidth || 1366;
        const height = window.innerHeight || 768;
        setDimensions({ width, height });

        // Retrieve params client-side to prevent hydration mismatches
        const params = new URLSearchParams(window.location.search);
        const token = params.get('token') || 'postman_test_123';
        const rawStreamUrl = params.get('stream_url') || process.env.NEXT_PUBLIC_STREAM_SERVER || "http://localhost:8080";
        setStreamToken(token);
        setWsServerUrl(rawStreamUrl);
    }, [])

    function connectWebSocket() {
        if (!dimensions || !wsServerUrl || !streamToken) return;

        const formattedUrl = wsServerUrl.replace(/^http:\/\//, 'ws://').replace(/^https:\/\//, 'wss://')
        const dpr = window.devicePixelRatio || 1;
        const ws = new WebSocket(`${formattedUrl}?token=${streamToken}&width=${dimensions.width}&height=${dimensions.height}&dpr=${dpr}`)
        wsRef.current = ws

        ws.onopen = () => {
            setStatus("connected")
            reconnectAttemptsRef.current = 0;
            canvasRef.current?.focus()
        }

        ws.onclose = () => {
            // If this was an intentional close (success), don't reconnect
            if (isIntentionalCloseRef.current) return;

            // Try to reconnect (user may have just switched apps for OTP)
            if (reconnectAttemptsRef.current < MAX_RECONNECT_ATTEMPTS) {
                setStatus("reconnecting");
                reconnectAttemptsRef.current += 1;
                console.log(`WebSocket closed. Reconnect attempt ${reconnectAttemptsRef.current}/${MAX_RECONNECT_ATTEMPTS}...`);

                reconnectTimerRef.current = setTimeout(() => {
                    connectWebSocket();
                }, RECONNECT_DELAY_MS);
            } else {
                // Max attempts exhausted — session timed out
                setStatus("disconnected");
                toast.error("Session timed out. Please try again.");
                router.push("/Jobs/profile");
            }
        }

        ws.onerror = () => {
            // onerror is always followed by onclose, so let onclose handle reconnection
        }

        ws.onmessage = (event) => {
            try {
                const msg = JSON.parse(event.data.toString())

                if (msg.type === 'frame') {
                    const img = new Image()

                    img.onload = () => {
                        const canvas = canvasRef.current;
                        if (!canvas || !dimensions) return;

                        // The buffer stays at the screen's physical size. Moving frames come at CSS-pixel
                        // size and are stretched to fill it; the sharp frame sent once the page is still
                        // fills it exactly. Its on-screen size is set in CSS, so it never jumps.
                        const ctx = canvas.getContext('2d')
                        if (ctx) {
                            ctx.imageSmoothingQuality = 'high'
                            ctx.drawImage(img, 0, 0, canvas.width, canvas.height)
                        }
                        if (!hasFrameRef.current) {
                            hasFrameRef.current = true
                            setHasFrame(true)
                        }
                    }

                    img.src = `data:image/jpeg;base64,${msg.data}`
                }
                else if (msg.type === 'focus_changed') {
                    if (msg.isInput) {
                        inputRef.current?.focus();
                    } else {
                        inputRef.current?.blur();
                    }
                }
                else if (msg.type === 'success') {
                    isIntentionalCloseRef.current = true;
                    setStatus("success")
                    toast.success("Connection successful!")
                    router.push('/')
                }
            }
            catch (error) {
                console.log(`Error parsing stream message ${error}`)
            }
        }
    }

    useEffect(() => {
        if (!dimensions || !wsServerUrl || !streamToken || !termsAccepted) return;

        connectWebSocket();

        return () => {
            // Clean up on unmount
            isIntentionalCloseRef.current = true;
            if (reconnectTimerRef.current) {
                clearTimeout(reconnectTimerRef.current);
            }
            wsRef.current?.close();
        }
    }, [streamToken, wsServerUrl, dimensions, termsAccepted])

    function scaleCalculationCoords(clientX: number, clientY: number) {
        const canvas = canvasRef.current;
        if (!canvas || !dimensions) return { x: 0, y: 0 };

        const rect = canvas.getBoundingClientRect();
        const scaleX = dimensions.width / rect.width;
        const scaleY = dimensions.height / rect.height;

        return {
            x: Math.round((clientX - rect.left) * scaleX),
            y: Math.round((clientY - rect.top) * scaleY),
        };
    }

    const handleMouseDown = (e: MouseEvent<HTMLCanvasElement>) => {
        if (wsRef.current?.readyState !== WebSocket.OPEN || !wsRef.current) {
            return;
        }
        const { x, y } = scaleCalculationCoords(e.clientX, e.clientY);
        wsRef.current.send(JSON.stringify({
            type: "mouse",
            x: x,
            y: y
        }));
    };

    const handleWheel = (e: WheelEvent<HTMLCanvasElement>) => {
        if (wsRef.current?.readyState !== WebSocket.OPEN || !wsRef.current) {
            return;
        }
        e.preventDefault();
        wsRef.current.send(JSON.stringify({
            type: 'scroll',
            deltaX: e.deltaX,
            deltaY: e.deltaY
        }));
    };

    const handleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
        if (wsRef.current?.readyState !== WebSocket.OPEN || !wsRef.current) {
            return;
        }

        // Only send control/navigation keys from onKeyDown.
        // Character keys are handled exclusively by handleInputChange
        // to prevent double-sending (canvas onKeyDown + input onKeyDown).
        const controlKeys = ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Tab', 'Enter', 'Backspace'];
        if (controlKeys.includes(e.key)) {
            e.preventDefault();
            wsRef.current.send(JSON.stringify({
                type: 'keyboard',
                key: e.key
            }));
        }
        // All printable characters flow through handleInputChange only
    };

    // Desktop-only: when canvas is focused (before any text field is clicked),
    // allow typing directly. Once a text field is focused, the hidden input
    // takes over and this stops firing.
    const handleCanvasKeyDown = (e: KeyboardEvent<HTMLCanvasElement>) => {
        // If the hidden input is focused, skip — it handles keys already
        if (document.activeElement === inputRef.current) return;

        if (wsRef.current?.readyState !== WebSocket.OPEN || !wsRef.current) return;
        e.preventDefault();
        wsRef.current.send(JSON.stringify({
            type: 'keyboard',
            key: e.key
        }));
    };

    const handleInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
        const val = e.target.value;
        if (wsRef.current?.readyState !== WebSocket.OPEN || !wsRef.current) {
            return;
        }

        if (val === "") {
            // Backspace fallback
            wsRef.current.send(JSON.stringify({
                type: 'keyboard',
                key: 'Backspace'
            }));
            setInputValue(" ");
        } else if (val.length > 1) {
            // New character(s) typed or pasted
            const addedText = val.substring(1);
            for (let i = 0; i < addedText.length; i++) {
                wsRef.current.send(JSON.stringify({
                    type: 'keyboard',
                    key: addedText[i]
                }));
            }
            setInputValue(" ");
        }
    };

    const handleTouchStart = (e: TouchEvent<HTMLCanvasElement>) => {
        if (e.touches.length === 1) {
            const touch = e.touches[0];
            touchStartRef.current = {
                x: touch.clientX,
                y: touch.clientY,
                time: Date.now()
            };
            lastTouchRef.current = {
                x: touch.clientX,
                y: touch.clientY
            };
            hasMovedRef.current = false;
        }
    };

    const handleTouchMove = (e: TouchEvent<HTMLCanvasElement>) => {
        if (!lastTouchRef.current || e.touches.length !== 1) return;

        const touch = e.touches[0];
        const deltaX = lastTouchRef.current.x - touch.clientX;
        const deltaY = lastTouchRef.current.y - touch.clientY;

        const start = touchStartRef.current;
        if (start) {
            const totalDist = Math.sqrt(
                Math.pow(touch.clientX - start.x, 2) +
                Math.pow(touch.clientY - start.y, 2)
            );
            if (totalDist > 20) {
                hasMovedRef.current = true;
            }
        }

        if (wsRef.current?.readyState === WebSocket.OPEN && (Math.abs(deltaX) > 0.5 || Math.abs(deltaY) > 0.5)) {
            // Scale scrolling for natural responsiveness on mobile screens
            wsRef.current.send(JSON.stringify({
                type: 'scroll',
                deltaX: Math.round(deltaX * 1.5),
                deltaY: Math.round(deltaY * 1.5)
            }));
        }

        lastTouchRef.current = {
            x: touch.clientX,
            y: touch.clientY
        };
    };

    const handleTouchEnd = (e: TouchEvent<HTMLCanvasElement>) => {
        if (!touchStartRef.current) return;

        const duration = Date.now() - touchStartRef.current.time;

        if (!hasMovedRef.current && duration < 500) {
            // Prevent the browser from synthesizing a compatibility `mousedown` / `click` event!
            // Without this, tapping on mobile fires both handleTouchEnd AND handleMouseDown,
            // sending TWO websocket messages to the backend, causing the infamous "double click".
            e.preventDefault();

            const { x, y } = scaleCalculationCoords(touchStartRef.current.x, touchStartRef.current.y);

            if (wsRef.current?.readyState === WebSocket.OPEN) {
                wsRef.current.send(JSON.stringify({
                    type: "mouse",
                    x: x,
                    y: y
                }));
            }
        }

        touchStartRef.current = null;
        lastTouchRef.current = null;
    };

    if (!termsAccepted) {
        return (
            <div className="w-screen h-screen bg-[#141414] flex items-center justify-center p-4">
                <div className="surface-card p-6 md:p-8 max-w-lg w-full shadow-2xl border border-white/[0.08] rounded-2xl bg-[#1A1A1A]">
                    <h2 className="text-2xl font-bold text-white mb-4">Terms and Conditions</h2>
                    <div className="text-gray-400 text-sm mb-6 space-y-4 max-h-60 overflow-y-auto pr-2 custom-scrollbar">
                        <p>By connecting your professional network account, you agree to the following:</p>
                        <ul className="list-disc pl-5 space-y-2">
                            <li>You are authorizing our AI Assistant to act on your behalf to fetch job listings and perform related tasks.</li>
                            <li>We temporarily process your session context securely. We do not store your raw password.</li>
                            <li>You can revoke access at any time from your profile settings.</li>
                            <li>You agree to our standard terms of service and privacy policy regarding third-party integrations.</li>
                        </ul>
                    </div>
                    <div className="flex gap-4 pt-2">
                        <button
                            onClick={() => router.push("/Jobs/profile")}
                            className="flex-1 py-3 px-4 rounded-xl border border-white/[0.08] text-white hover:bg-white/[0.05] transition-all cursor-pointer"
                        >
                            Disagree
                        </button>
                        <button
                            onClick={() => setTermsAccepted(true)}
                            className="flex-1 py-3 px-4 rounded-xl bg-emerald-500 text-black font-semibold hover:bg-emerald-400 transition-all cursor-pointer"
                        >
                            Agree & Connect
                        </button>
                    </div>
                </div>
            </div>
        );
    }

    // Show reconnecting overlay
    if (status === 'reconnecting') {
        return (
            <div className="w-screen h-screen bg-[#F3F2EF] flex items-center justify-center">
                <div className="flex flex-col items-center gap-3">
                    <div className="w-8 h-8 rounded-full border-2 border-blue-500/30 border-t-blue-500 animate-spin" />
                    <p className="text-gray-600 text-sm font-medium">Reconnecting...</p>
                    <p className="text-gray-400 text-xs">Please wait while we restore your session</p>
                </div>
            </div>
        );
    }

    if (dimensions && status === 'connecting') {
        return (
            <div className="w-screen h-screen bg-[#F3F2EF]">
                <ConnectingScreen step={1} onCancel={() => router.push("/Jobs/profile")} />
            </div>
        )
    }

    if (!dimensions || status === 'success' || status === 'error' || status === 'disconnected' || status === 'connecting') {
        return <div className="w-screen h-screen bg-[#F3F2EF]" />
    }

    return (
        <div className="w-screen h-screen flex items-center justify-center bg-white overflow-hidden select-none touch-none">
            {/* Hidden capture input for virtual keyboard */}
            <input
                ref={inputRef}
                type="text"
                value={inputValue}
                onChange={handleInputChange}
                onKeyDown={handleKeyDown}
                className="absolute opacity-0 pointer-events-none w-px h-px p-0 border-0 top-0 left-0 -z-10"
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck="false"
            />


            {/* The browser is connected, but LinkedIn hasn't drawn its first picture yet */}
            {!hasFrame && <ConnectingScreen step={2} onCancel={() => router.push("/Jobs/profile")} />}

            {/* Canvas representing remote browser viewport */}
            <canvas
                ref={canvasRef}
                width={Math.round(dimensions!.width * pixelRatio)}
                height={Math.round(dimensions!.height * pixelRatio)}
                style={{ width: dimensions!.width, height: dimensions!.height }}
                onMouseDown={handleMouseDown}
                onWheel={handleWheel}
                onKeyDown={handleCanvasKeyDown}
                onTouchStart={handleTouchStart}
                onTouchMove={handleTouchMove}
                onTouchEnd={handleTouchEnd}
                tabIndex={0}
                className="max-w-full max-h-full object-contain cursor-default"
            />
        </div>
    );
}