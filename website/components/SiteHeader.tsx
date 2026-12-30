import Link from "next/link";
import { ThemeToggle } from "@/components/ThemeToggle";

const NAV_ITEMS = [
  { label: "Studio", href: "/#studio" },
  { label: "Topology", href: "/#topology" },
  { label: "Reference", href: "/reference/" },
  { label: "Architecture", href: "/architecture/" },
  { label: "Changelog", href: "/changelog/" },
] as const;

export function SiteHeader({
  githubUrl,
  installCount,
}: {
  githubUrl: string;
  installCount: number;
}) {
  const formattedInstalls = new Intl.NumberFormat("en-US").format(installCount);

  return (
    <header className="site-header">
      <div className="container header-bar">
        <Link href="/" className="brand-link" aria-label="secondmate home">
          <span className="brand-mark" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 20 20" fill="none">
              <rect
                x="1.5"
                y="1.5"
                width="17"
                height="17"
                rx="4"
                stroke="currentColor"
                strokeWidth="1.5"
              />
              <path
                d="M6 7.25h8M6 12.75h8M10 4.75v10.5"
                stroke="currentColor"
                strokeWidth="1.4"
                strokeLinecap="round"
              />
              <circle cx="7.2" cy="7.25" r="1.35" fill="currentColor" />
              <circle cx="12.8" cy="12.75" r="1.35" fill="currentColor" />
            </svg>
          </span>
          <span className="brand-wordmark">secondmate</span>
        </Link>

        <nav className="header-nav-desktop" aria-label="Primary">
          {NAV_ITEMS.map((item) => (
            <Link key={item.href} href={item.href} className="header-nav-link">
              {item.label}
            </Link>
          ))}
        </nav>

        <div className="header-actions">
          <a
            href={githubUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="header-github-pill"
            aria-label={`secondmate on GitHub (${formattedInstalls} installs)`}
          >
            <svg
              width="14"
              height="14"
              viewBox="0 0 16 16"
              fill="currentColor"
              aria-hidden="true"
            >
              <path d="M8 0c4.42 0 8 3.58 8 8a8.013 8.013 0 0 1-5.45 7.59c-.4.08-.55-.17-.55-.38 0-.27.01-1.13.01-2.2 0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 0-.88-.31-1.59-.82-2.15.08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82-.64-.18-1.32-.27-2-.27-.68 0-1.36.09-2 .27-1.53-1.03-2.2-.82-2.2-.82-.44 1.1-.16 1.92-.08 2.12-.51.56-.82 1.28-.82 2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 1.07-.46.21-1.61.55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38.01.53.34.19.73.9.82 1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01 1.49 0 .21-.15.45-.55.38A7.995 7.995 0 0 1 0 8c0-4.42 3.58-8 8-8Z" />
            </svg>
            <span className="header-github-label">GitHub</span>
            <span className="header-github-count tabular">{formattedInstalls}</span>
          </a>

          <ThemeToggle />

          <Link href="/#install" className="btn-solid btn-header-cta">
            Install
          </Link>
        </div>
      </div>

      <nav className="header-nav-mobile" aria-label="Mobile primary">
        <div className="container header-nav-mobile-inner">
          {NAV_ITEMS.map((item) => (
            <Link key={item.href} href={item.href} className="header-mobile-link">
              {item.label}
            </Link>
          ))}
        </div>
      </nav>
    </header>
  );
}
