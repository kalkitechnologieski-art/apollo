import type { Metadata, Viewport } from 'next';
import { Inter, JetBrains_Mono, Space_Grotesk } from 'next/font/google';
import { AppProviders } from '../components/providers';
import './globals.css';

const sans = Inter({
  subsets: ['latin'],
  variable: '--font-kalki-sans',
  display: 'swap',
});

const display = Space_Grotesk({
  subsets: ['latin'],
  variable: '--font-kalki-display',
  display: 'swap',
});

const mono = JetBrains_Mono({
  subsets: ['latin'],
  variable: '--font-kalki-mono',
  display: 'swap',
});

export const metadata: Metadata = {
  title: {
    default: 'ASTRADESK — by KALKI Intelligence',
    template: '%s · ASTRADESK',
  },
  description:
    'Work your own intelligence pipeline: consumers found, evidence behind every claim, and approvals you control.',
  applicationName: 'ASTRADESK',
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  themeColor: '#02040A',
  colorScheme: 'dark',
  width: 'device-width',
  initialScale: 1,
  // Lets env(safe-area-inset-*) resolve on notched phones; zoom is never disabled.
  viewportFit: 'cover',
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" data-perf="balanced" className={`${sans.variable} ${mono.variable} ${display.variable}`}>
      <body className="kk-grain font-sans text-base antialiased">
        <a
          href="#kalki-main"
          className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-[80] focus:rounded-[var(--radius-sm)] focus:bg-silver-200 focus:px-3 focus:py-2 focus:text-sm focus:text-obsidian-950"
        >
          Skip to main content
        </a>
        <AppProviders>{children}</AppProviders>
      </body>
    </html>
  );
}
