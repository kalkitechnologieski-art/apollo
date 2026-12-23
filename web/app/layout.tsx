import type { Metadata, Viewport } from 'next';
import { Inter, JetBrains_Mono } from 'next/font/google';
import { AppProviders } from '../components/providers';
import './globals.css';

const sans = Inter({
  subsets: ['latin'],
  variable: '--font-kalki-sans',
  display: 'swap',
});

const mono = JetBrains_Mono({
  subsets: ['latin'],
  variable: '--font-kalki-mono',
  display: 'swap',
});

export const metadata: Metadata = {
  title: {
    default: 'KALKI OS — client console',
    template: '%s · KALKI OS',
  },
  description:
    'Work your own intelligence pipeline: consumers found, evidence behind every claim, and approvals you control.',
  applicationName: 'KALKI OS',
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  themeColor: '#0B132B',
  colorScheme: 'dark',
  width: 'device-width',
  initialScale: 1,
  // Lets env(safe-area-inset-*) resolve on notched phones; zoom is never disabled.
  viewportFit: 'cover',
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={`${sans.variable} ${mono.variable}`}>
      <body className="font-sans text-base antialiased">
        <a
          href="#kalki-main"
          className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-[80] focus:rounded-[var(--radius-sm)] focus:bg-gold-500 focus:px-3 focus:py-2 focus:text-sm focus:text-obsidian-950"
        >
          Skip to main content
        </a>
        <AppProviders>{children}</AppProviders>
      </body>
    </html>
  );
}
