import Link from "next/link";

export default function NotFound() {
  return (
    <div className="container not-found-wrap">
      <p className="section-kicker tabular">404 · UNVERIFIED ROUTE</p>
      <h1 className="section-h2">This page never passed review.</h1>
      <p className="section-sub">
        The route you requested does not exist — or the rival checker refused it.
      </p>
      <div className="closing-links">
        <Link className="btn-solid" href="/">
          Back to secondmate
        </Link>
        <Link className="btn-outline" href="/reference/">
          Technical reference
        </Link>
      </div>
    </div>
  );
}
