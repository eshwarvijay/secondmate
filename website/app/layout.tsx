import type { Metadata, Viewport } from "next";
import localFont from "next/font/local";
import "./globals.css";
import { SiteHeader } from "@/components/SiteHeader";
import { SiteFooter } from "@/components/SiteFooter";
import { getBinScriptCount, getCloneCount, getPluginMeta } from "@/lib/repo";
import { isMitLicensed } from "@/lib/parse";

const inter = localFont({
  src: "./fonts/InterVariable.woff2",
  variable: "--font-sans",
  display: "swap",
  adjustFontFallback: "Arial",
  weight: "100 900",
});

const plugin = getPluginMeta();
const installCount = getCloneCount();
const scriptCount = getBinScriptCount();
const mitLicensed = isMitLicensed();

export const metadata: Metadata = {
  metadataBase: new URL(plugin.homepage),
  title: {
    default: "secondmate — Cross-Model Maker/Checker Control Plane",
    template: "%s — secondmate",
  },
  description: plugin.description,
  openGraph: {
    title: "secondmate — One model writes. A rival breaks it.",
    description: plugin.description,
    url: plugin.homepage,
    siteName: "secondmate",
    type: "website",
  },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#ffffff" },
    { media: "(prefers-color-scheme: dark)", color: "#0d0e11" },
  ],
};

const THEME_INIT_SCRIPT = `(function(){try{var s=localStorage.getItem("sm-theme");var t=(s==="dark"||s==="light")?s:(window.matchMedia&&window.matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light");var r=document.documentElement;r.dataset.theme=t;r.style.colorScheme=t;if(s==="dark"||s==="light"){var c=t==="dark"?"#0d0e11":"#ffffff";var m=document.querySelectorAll('meta[name="theme-color"]');for(var i=0;i<m.length;i++){m[i].setAttribute("content",c);}}}catch(e){document.documentElement.dataset.theme="light";}})();`;

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={inter.variable} suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }} />
      </head>
      <body>
        <SiteHeader githubUrl={plugin.homepage} installCount={installCount} />
        <main id="main-content">{children}</main>
        <SiteFooter
          githubUrl={plugin.homepage}
          version={plugin.version}
          mitLicensed={mitLicensed}
          scriptCount={scriptCount}
        />
      </body>
    </html>
  );
}
