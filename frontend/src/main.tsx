import React, { useEffect, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { Button, Glass, SegmentedControl, Switch, Toolbar } from "glisse";
import "glisse/styles.css";

function SunIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41" />
    </svg>
  );
}

function MoonIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
      <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
    </svg>
  );
}

function SparkleIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
      <path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z" />
    </svg>
  );
}

function ArrowUpIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
      <path d="m18 15-6-6-6 6" />
    </svg>
  );
}

function isLiquidGlassActive(): boolean {
  return document.documentElement.getAttribute("data-vt-liquid-glass") === "on";
}

function isRtl(): boolean {
  return document.documentElement.getAttribute("dir") === "rtl";
}

function isDarkMode(): boolean {
  return document.documentElement.getAttribute("data-theme") === "dark";
}

/**
 * Controlled Glisse Switch mounted inside the Appearance Customizer.
 * Uses Glisse's Switch (`checked` + `onCheckedChange`) and dispatches
 * `vt:glisse-toggle-change` to keep the customizer state in sync.
 */
function GlisseAppearanceSwitch({
  initialChecked,
  label,
}: {
  initialChecked: boolean;
  label: string;
}) {
  const [checked, setChecked] = useState(initialChecked);

  useEffect(() => {
    const onSync = (evt: Event) => {
      const detail = (evt as CustomEvent<{ liquid_glass?: boolean }>).detail;
      if (detail && typeof detail.liquid_glass === "boolean") {
        setChecked(detail.liquid_glass);
      }
    };
    window.addEventListener("vt:appearance-state-sync", onSync);
    return () => window.removeEventListener("vt:appearance-state-sync", onSync);
  }, []);

  const handleCheckedChange = (next: boolean) => {
    setChecked(next);
    window.dispatchEvent(
      new CustomEvent("vt:glisse-toggle-change", {
        detail: { liquid_glass: next },
      })
    );
  };

  return (
    <Switch
      aria-label={label}
      checked={checked}
      onCheckedChange={handleCheckedChange}
    />
  );
}

/**
 * Live interactive Glisse Liquid Glass preview card inside Appearance Customizer.
 * Places `<Glass>` and Glisse controls over a `data-glisse-backdrop` surface.
 */
function GlisseAppearancePreview() {
  const [active, setActive] = useState(isLiquidGlassActive);
  const [range, setRange] = useState("week");
  const rtl = isRtl();

  useEffect(() => {
    const onSync = (evt: Event) => {
      const detail = (evt as CustomEvent<{ liquid_glass?: boolean }>).detail;
      if (detail && typeof detail.liquid_glass === "boolean") {
        setActive(detail.liquid_glass);
      }
    };
    const observer = new MutationObserver(() => {
      setActive(isLiquidGlassActive());
    });
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-vt-liquid-glass"],
    });
    window.addEventListener("vt:appearance-state-sync", onSync);
    return () => {
      observer.disconnect();
      window.removeEventListener("vt:appearance-state-sync", onSync);
    };
  }, []);

  if (!active) return null;

  const items = rtl
    ? [
        { value: "day", label: "امروز" },
        { value: "week", label: "هفتگی" },
        { value: "month", label: "ماهانه" },
      ]
    : [
        { value: "day", label: "Day" },
        { value: "week", label: "Week" },
        { value: "month", label: "Month" },
      ];

  return (
    <div
      style={{
        position: "relative",
        borderRadius: 18,
        padding: 16,
        marginTop: 12,
      }}
    >
      <div
        data-glisse-backdrop=""
        aria-hidden="true"
        style={{
          position: "absolute",
          inset: 0,
          borderRadius: 18,
          background:
            "radial-gradient(80% 80% at 15% 20%, var(--accent, #3b82f6) 0%, transparent 65%), radial-gradient(75% 75% at 85% 85%, #a855f7 0%, transparent 65%), linear-gradient(135deg, var(--bg-canvas, #09090b), var(--bg-surface-elevated, #18181b))",
          opacity: 0.75,
        }}
      />
      <div style={{ position: "relative", display: "grid", gap: 12 }}>
        <Glass style={{ borderRadius: 20, padding: 14 }}>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              flexWrap: "wrap",
            }}
          >
            <div style={{ fontSize: 12, fontWeight: 800 }}>
              {rtl ? "پیش‌نمایش زنده Glisse (React)" : "Live Glisse (React) Preview"}
            </div>
            <SegmentedControl
              aria-label={rtl ? "بازه پیش‌نمایش" : "Preview range"}
              size="sm"
              items={items}
              value={range}
              onValueChange={setRange}
            />
          </div>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 8,
              marginTop: 12,
            }}
          >
            <span style={{ fontSize: 11, opacity: 0.85 }}>
              {rtl ? "کنترل‌های واقعی Liquid Glass" : "Real Liquid Glass controls"}
            </span>
            <div style={{ display: "flex", gap: 8 }}>
              <Button size="sm">
                {rtl ? "شیشه‌ای" : "Glass"}
              </Button>
              <Button size="sm" variant="filled">
                {rtl ? "اصلی" : "Primary"}
              </Button>
            </div>
          </div>
        </Glass>
      </div>
    </div>
  );
}

/**
 * Floating Glisse Toolbar mounted globally when Liquid Glass is turned ON.
 * Provides real Glisse controls (theme toggle, Appearance link, scroll-to-top)
 * floating over the marked `data-glisse-backdrop`.
 */
function GlisseFloatingToolbar({ appearanceHref }: { appearanceHref: string }) {
  const [active, setActive] = useState(isLiquidGlassActive);
  const [dark, setDark] = useState(isDarkMode);
  const rtl = isRtl();

  useEffect(() => {
    const sync = () => {
      setActive(isLiquidGlassActive());
      setDark(isDarkMode());
    };
    const observer = new MutationObserver(sync);
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-vt-liquid-glass", "data-theme"],
    });
    return () => observer.disconnect();
  }, []);

  if (!active) return null;

  return (
    <div
      style={{
        position: "fixed",
        bottom: 16,
        insetInlineEnd: 16,
        zIndex: 35,
      }}
    >
      <Toolbar
        aria-label={rtl ? "نوار ابزار شیشه‌ای" : "Liquid Glass Toolbar"}
        items={[
          [
            {
              label: dark ? (rtl ? "روشن" : "Light") : rtl ? "تاریک" : "Dark",
              icon: dark ? <SunIcon /> : <MoonIcon />,
              onSelect: () => {
                if (typeof (window as unknown as { toggleValhallaTheme?: () => void }).toggleValhallaTheme === "function") {
                  (window as unknown as { toggleValhallaTheme: () => void }).toggleValhallaTheme();
                }
              },
            },
            {
              label: rtl ? "ظاهر" : "Theme",
              icon: <SparkleIcon />,
              href: appearanceHref,
            },
            {
              label: rtl ? "بالا" : "Top",
              icon: <ArrowUpIcon />,
              onSelect: () => window.scrollTo({ top: 0, behavior: "smooth" }),
            },
          ],
        ]}
      />
    </div>
  );
}

const mountedRoots = new WeakMap<Element, Root>();

function mountAll() {
  const switchHost = document.getElementById("vt-glisse-switch-mount");
  if (switchHost && !mountedRoots.has(switchHost)) {
    const initialChecked = switchHost.getAttribute("data-checked") === "true";
    const label = switchHost.getAttribute("data-label") || "Toggle Liquid Glass";
    const root = createRoot(switchHost);
    mountedRoots.set(switchHost, root);
    root.render(<GlisseAppearanceSwitch initialChecked={initialChecked} label={label} />);
  }

  const previewHost = document.getElementById("vt-glisse-preview-mount");
  if (previewHost && !mountedRoots.has(previewHost)) {
    const root = createRoot(previewHost);
    mountedRoots.set(previewHost, root);
    root.render(<GlisseAppearancePreview />);
  }

  const toolbarHost = document.getElementById("vt-glisse-toolbar-mount");
  if (toolbarHost && !mountedRoots.has(toolbarHost)) {
    const appearanceHref = toolbarHost.getAttribute("data-appearance-href") || "/student/appearance";
    const root = createRoot(toolbarHost);
    mountedRoots.set(toolbarHost, root);
    root.render(<GlisseFloatingToolbar appearanceHref={appearanceHref} />);
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", mountAll);
} else {
  mountAll();
}
document.addEventListener("htmx:afterSwap", mountAll);
