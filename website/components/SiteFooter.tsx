import Link from "next/link";

export function SiteFooter({
  githubUrl,
  version,
  mitLicensed,
  scriptCount,
}: {
  githubUrl: string;
  version: string;
  mitLicensed: boolean;
  scriptCount: number;
}) {
  return (
    <footer className="site-footer">
      <div className="container footer-grid">
        <div className="footer-col">
          <p className="footer-heading">Product</p>
          <ul className="footer-list">
            <li>
              <Link href="/#studio">Supervisor Studio</Link>
            </li>
            <li>
              <Link href="/#topology">System Topology</Link>
            </li>
            <li>
              <Link href="/#install">Quick Install</Link>
            </li>
          </ul>
        </div>

        <div className="footer-col">
          <p className="footer-heading">Documentation</p>
          <ul className="footer-list">
            <li>
              <Link href="/reference/">Technical Reference</Link>
            </li>
            <li>
              <Link href="/architecture/">Architecture</Link>
            </li>
            <li>
              <Link href="/changelog/">Changelog</Link>
            </li>
          </ul>
        </div>

        <div className="footer-col">
          <p className="footer-heading">Ecosystem</p>
          <ul className="footer-list">
            <li>
              <a href={githubUrl} target="_blank" rel="noopener noreferrer">
                Claude Code
              </a>
            </li>
            <li>
              <a href={githubUrl} target="_blank" rel="noopener noreferrer">
                Antigravity (agy) &amp; Pi
              </a>
            </li>
            <li>
              <a href="https://herdr.dev/" target="_blank" rel="noopener noreferrer">
                Herdr &amp; Funes
              </a>
            </li>
          </ul>
        </div>

        <div className="footer-col">
          <p className="footer-heading">Project</p>
          <ul className="footer-list">
            <li>
              <a href={githubUrl} target="_blank" rel="noopener noreferrer">
                GitHub Repository
              </a>
            </li>
            <li>
              <span className="footer-meta tabular">
                v{version}
                {mitLicensed ? " · MIT License" : ""}
              </span>
            </li>
            <li>
              <span className="footer-meta tabular">{scriptCount} deterministic bin/ tools</span>
            </li>
          </ul>
        </div>
      </div>

      <div className="container footer-bottom">
        <span>secondmate — cross-model maker/checker verification control plane.</span>
        <span className="tabular">SHA-pinned human holds · R1 family separation</span>
      </div>
    </footer>
  );
}
