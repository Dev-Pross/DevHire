"use client";
import { useEffect, useState } from "react";

// Shown while the LinkedIn connector starts, which can take most of a minute when the servers
// are waking up. A toast that disappears made it look as if nothing was happening.

const STEPS = ["Creating a secure link", "Starting a private browser", "Opening LinkedIn sign-in"];

const TIPS = [
  "You only sign in once. HireHawk keeps the session, so your runs don't ask again.",
  "If LinkedIn sends you a code, switch apps to get it. The browser waits for you for a minute.",
  "This browser runs on our server, so it works the same on your phone and your laptop.",
  "The first start of the day takes longest while the servers wake up.",
  "Keep this tab open until you see your LinkedIn feed. HireHawk saves everything then.",
  "Once connected, HireHawk can tailor your resume and apply to Easy Apply jobs for you.",
];

const SLOW_AFTER_S = 45;

type Props = {
  step: 0 | 1 | 2;
  error?: string | null;
  onCancel?: () => void;
  onClose?: () => void;
};

export default function ConnectingScreen({ step, error, onCancel, onClose }: Props) {
  const [seconds, setSeconds] = useState(0);
  const [tip, setTip] = useState(0);

  useEffect(() => {
    if (error) return;
    const clock = setInterval(() => setSeconds((s) => s + 1), 1000);
    const tips = setInterval(() => setTip((t) => (t + 1) % TIPS.length), 5000);
    return () => {
      clearInterval(clock);
      clearInterval(tips);
    };
  }, [error]);

  // Moves quickly at first, then slows near the end, and never reaches 100% on its own
  const progress = Math.min(92, Math.round(((step + 1 - Math.exp(-seconds / 12)) / STEPS.length) * 100));

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center p-4 bg-black/80 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-live="polite"
    >
      <div className="surface-card border border-white/[0.08] max-w-md w-full p-6 md:p-8 space-y-6 shadow-2xl rounded-2xl">
        <div className="flex items-center gap-4">
          <div className="relative w-12 h-12 flex-shrink-0">
            {!error && <div className="absolute inset-0 rounded-full border-2 border-sky-500/20 border-t-sky-400 animate-spin" />}
            <div className={`absolute inset-2 rounded-lg flex items-center justify-center font-bold text-white ${error ? "bg-red-600" : "bg-[#0A66C2]"}`}>
              in
            </div>
          </div>
          <div>
            <h3 className="text-lg font-bold text-white">{error ? "Couldn't connect" : "Connecting LinkedIn"}</h3>
            {!error && <p className="text-gray-400 text-sm">{seconds}s · usually under a minute</p>}
          </div>
        </div>

        {error ? (
          <p className="text-gray-300 text-sm leading-relaxed">{error}</p>
        ) : (
          <>
            <ol className="space-y-3">
              {STEPS.map((label, i) => (
                <li key={label} className="flex items-center gap-3 text-sm">
                  {i < step ? (
                    <span className="w-5 h-5 rounded-full bg-emerald-500 text-black flex items-center justify-center text-xs font-bold">✓</span>
                  ) : i === step ? (
                    <span className="w-5 h-5 rounded-full border-2 border-sky-500/30 border-t-sky-400 animate-spin" />
                  ) : (
                    <span className="w-5 h-5 rounded-full border border-white/20" />
                  )}
                  <span className={i <= step ? "text-white" : "text-gray-500"}>{label}</span>
                </li>
              ))}
            </ol>

            <div className="h-1.5 w-full rounded-full bg-white/[0.06] overflow-hidden">
              <div className="h-full rounded-full bg-sky-500 transition-all duration-1000 ease-out" style={{ width: `${progress}%` }} />
            </div>

            <p key={tip} className="text-gray-300 text-sm leading-relaxed min-h-[3rem] animate-[fadeIn_0.6s_ease-out]">
              {seconds >= SLOW_AFTER_S ? "This is taking longer than usual, but it's still working. Please keep this page open." : TIPS[tip]}
            </p>
          </>
        )}

        {(error ? onClose : onCancel) && (
          <button
            onClick={error ? onClose : onCancel}
            className="w-full bg-white/[0.05] hover:bg-white/[0.1] border border-white/[0.08] text-white font-medium py-3 px-4 rounded-xl transition-all duration-300 cursor-pointer"
          >
            {error ? "Close" : "Cancel"}
          </button>
        )}
      </div>
    </div>
  );
}
