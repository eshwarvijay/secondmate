"use client";

/**
 * Zero-CLS, zero-flash theme toggle.
 * Visibility of sun vs moon is driven purely by `html[data-theme="dark"]` in CSS
 * (initialized synchronously in `<head>` before first paint), stacked in a 1-cell
 * grid so hydration never mutates layout or flashes the wrong icon.
 */
export function ThemeToggle() {
  const handleToggle = () => {
    const root = document.documentElement;
    const current = root.dataset.theme === "dark" ? "dark" : "light";
    const next = current === "dark" ? "light" : "dark";
    root.dataset.theme = next;
    root.style.colorScheme = next;

    try {
      localStorage.setItem("sm-theme", next);
    } catch {
      // Storage disabled
    }

    const themeColor = next === "dark" ? "#0d0e11" : "#ffffff";
    const metas = document.querySelectorAll('meta[name="theme-color"]');
    metas.forEach((meta) => {
      meta.setAttribute("content", themeColor);
    });

    window.dispatchEvent(new CustomEvent("sm-theme-change", { detail: next }));
  };

  return (
    <button
      type="button"
      className="theme-toggle-btn"
      onClick={handleToggle}
      aria-label="Toggle color theme"
      title="Toggle light / dark theme"
    >
      <span className="theme-toggle-grid" aria-hidden="true">
        <svg
          className="theme-icon theme-icon-sun"
          width="15"
          height="15"
          viewBox="0 0 16 16"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          <circle cx="8" cy="8" r="3" />
          <path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1" />
        </svg>
        <svg
          className="theme-icon theme-icon-moon"
          width="15"
          height="15"
          viewBox="0 0 16 16"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          <path d="M13.5 9.8A5.8 5.8 0 0 1 6.2 2.5a5.8 5.8 0 1 0 7.3 7.3Z" />
        </svg>
      </span>
    </button>
  );
}
