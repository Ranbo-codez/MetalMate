# Security

MetalMate takes screenshots of the window you choose and runs chess engines on your Mac, so security
problems matter.

**Please report security problems privately**, not as a public issue:
[report a vulnerability](https://github.com/Ranbo-codez/MetalMate/security/advisories/new).
Include what you found, how to reproduce it and which version you used.

## How MetalMate protects you

- **Engines are locked in.** They run in macOS's sandbox without network, without changing files and without access
  to the screen, unless you allow an engine the network and files yourself.
- **Downloads are checked.** Engines only come from GitHub's and Homebrew's servers over HTTPS (redirects
  elsewhere are refused), must match the published checksum and size, and can't unpack outside their own folder.
- **No code from outside.** The app uses macOS's hardened runtime and ignores environment settings that would make it
  load other libraries. It never starts a program just because it was found in your Downloads folder.
- **Private data stays private.** Only you can read the data folder. Page and window titles aren't logged, and pictures
  are only kept (on your Mac) if they show a chessboard.

What it can't promise yet: MetalMate isn't signed with an Apple developer certificate, so macOS can't confirm who made
your copy. That's why the download source and checksum below matter.

## Versions and downloads

Only the latest release gets security fixes. Download MetalMate only from this repository's
[Releases](https://github.com/Ranbo-codez/MetalMate/releases) page; copies from anywhere else may have
been changed. Each release lists the SHA-256 of its DMG so you can check your download:

```bash
shasum -a 256 ~/Downloads/MetalMate.dmg
```
