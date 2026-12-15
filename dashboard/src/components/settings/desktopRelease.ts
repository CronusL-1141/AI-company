import type { DesktopReleaseStatus } from '@/api/desktop';

const RELEASES = 'https://github.com/CronusL-1141/AI-company/releases';
const STABLE_VERSION = /^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$/;

const PACKAGES = [
  ['macos-arm64', 'aarch64-apple-darwin', '.dmg'],
  ['macos-x64', 'x86_64-apple-darwin', '.dmg'],
  ['windows-x64', 'x86_64-pc-windows-msvc', '-setup.exe'],
  ['linux-deb', 'x86_64-unknown-linux-gnu', '.deb'],
  ['linux-rpm', 'x86_64-unknown-linux-gnu', '.rpm'],
] as const;

export interface DesktopDownload {
  platform: (typeof PACKAGES)[number][0];
  url: string;
  matches: boolean;
}

export function desktopRelease(result: DesktopReleaseStatus, target?: string | null) {
  const version = result.latest_version;
  if (typeof version !== 'string' || version.length >= 64 || !STABLE_VERSION.test(version)
      || version !== version.trim()) return;

  const releaseUrl = result.release_url;
  const notes = releaseUrl === `${RELEASES}/tag/v${version}` || releaseUrl === `${RELEASES}/tag/${version}`
    ? releaseUrl : undefined;
  const downloads: DesktopDownload[] = [];
  if (notes && !result.stale && result.status === 'update_available') {
    for (const [platform, rustTarget, suffix] of PACKAGES) {
      const expected = `${RELEASES}/download/v${version}/AI-Team-OS-${version}-${platform}${suffix}`;
      if (result.desktop_downloads?.[platform] === expected) {
        downloads.push({ platform, url: expected, matches: target === rustTarget });
      }
    }
  }
  return { version, notes, downloads };
}
