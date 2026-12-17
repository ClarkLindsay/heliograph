<p align="center"><img src="heliograph/logos/flash.svg" width="112" alt="Heliograph icon"></p>

<h1 align="center">Heliograph</h1>

<h3 align="center">One update. Every bookshelf.</h3>

<p align="center">Update a book on <a href="https://hardcover.app">Hardcover</a>, and your other shelves follow.</p>

<p align="center">
<a href="https://github.com/ClarkLindsay/heliograph/releases/latest"><img src="https://img.shields.io/github/v/release/ClarkLindsay/heliograph?label=release&color=f59e0b" alt="Latest release"></a>
<a href="https://github.com/ClarkLindsay/heliograph/actions/workflows/docker.yml"><img src="https://img.shields.io/github/actions/workflow/status/ClarkLindsay/heliograph/docker.yml?branch=main&label=tests" alt="Tests"></a>
<a href="https://github.com/ClarkLindsay/heliograph/pkgs/container/heliograph"><img src="https://img.shields.io/badge/Docker-ghcr.io-2496ed?logo=docker&logoColor=white" alt="Docker image"></a>
<a href="LICENSE"><img src="https://img.shields.io/github/license/ClarkLindsay/heliograph?color=8b5cff" alt="MIT license"></a>
</p>

<p align="center">
<a href="https://github.com/ClarkLindsay/heliograph/wiki/Goodreads"><img src="https://img.shields.io/badge/Goodreads-5b4636" alt="Goodreads"></a>
<a href="https://github.com/ClarkLindsay/heliograph/wiki/StoryGraph"><img src="https://img.shields.io/badge/StoryGraph-1a9aa3" alt="StoryGraph"></a>
<a href="https://github.com/ClarkLindsay/heliograph/wiki/Fable"><img src="https://img.shields.io/badge/Fable-7b4fd6" alt="Fable"></a>
<a href="https://github.com/ClarkLindsay/heliograph/wiki/Pagebound"><img src="https://img.shields.io/badge/Pagebound-2f6fed" alt="Pagebound"></a>
<a href="https://github.com/ClarkLindsay/heliograph/wiki/LibraryThing"><img src="https://img.shields.io/badge/LibraryThing-3b6ea5" alt="LibraryThing"></a>
</p>

<p align="center"><img src="docs/hero.webp" width="900" alt="Heliograph's Books tab on a computer and its Home tab on a phone"></p>

<p align="center">
<a href="#quick-start"><b>Quick start</b></a> •
<a href="https://github.com/ClarkLindsay/heliograph/wiki">Wiki</a> •
<a href="https://github.com/ClarkLindsay/heliograph/wiki/Using-Heliograph">Tour</a> •
<a href="https://github.com/ClarkLindsay/heliograph/releases">Releases</a> •
<a href="CHANGELOG.md">Changelog</a> •
<a href="https://github.com/ClarkLindsay/heliograph/issues">Questions and ideas</a>
</p>

---

Heliograph is a small self-hosted app that copies your reading from Hardcover to **Goodreads, StoryGraph, Fable,
Pagebound and LibraryThing**.

<p align="center"><a href="https://github.com/user-attachments/assets/d3a25816-35db-404a-8d11-4b610b5c6ee9"><img src="docs/video.webp" width="720" alt="Watch the video (49 seconds): finish a book on Hardcover, and five other services follow"></a></p>

## What it does
| Feature | What you get |
|---|---|
| 🔄 **Syncs your reading** | Status, progress, dates, ratings, reviews, favorites and owned books, as far as each service supports them |
| ➡️ **Goes one way** | Syncing only reads Hardcover and never changes it |
| 🛡️ **No surprises** | Every service starts off, and you can preview an import before it runs |
| 🩺 **Checks itself** | Compares each service with Hardcover, and puts right what you pick |
| 💾 **Backs up Hardcover** | A daily copy of your library, to download or to put something back from |
| 📊 **Shows your reading** | Your goal, reading stats, and your year or month in books to share |
| 📅 **Knows what's next** | The next book in each series, with a release calendar |
| 🔔 **Tells you when it matters** | On your phone, by ntfy, email or webhook |
| 📱 **Fits your phone** | Add it to your Home Screen and use it like an app |

It also works with [BookOrbit](https://github.com/ClarkLindsay/heliograph/wiki/BookOrbit), if you use it.

<table>
<tr>
<td width="50%"><img src="docs/home.webp" alt="Home: your services, and the books you're reading"></td>
<td width="50%"><img src="docs/reading.webp" alt="Reading: your goal and reading stats"></td>
</tr>
<tr>
<td align="center">Your services, and when you'll finish</td>
<td align="center">Your goal and reading stats</td>
</tr>
</table>

## Quick start
You need [Docker](https://docs.docker.com/get-started/get-docker/) with Compose v2, and a Hardcover account.

1. Save `docker-compose.yml` from the [latest release](https://github.com/ClarkLindsay/heliograph/releases/latest) into
   an empty folder, and set `TZ` in it to your time zone.
2. In that folder, start it and find the **setup code** in the log:
   ```sh
   docker compose up -d
   docker compose logs heliograph
   ```
3. Open <http://localhost:8080> and create your account with the setup code.
4. In **Settings**, connect Hardcover (**Sign in with Hardcover**, or paste an
   [API key](https://hardcover.app/account/api)), then turn on your services.

By default Heliograph sends only what changes from then on. To copy your existing library too, see
[Your first sync](https://github.com/ClarkLindsay/heliograph/wiki/First-Sync).

> [!TIP]
> Saved passwords and cookies are stored as plain text unless you
> [turn on encryption](https://github.com/ClarkLindsay/heliograph/wiki/Security#encrypting-stored-credentials).
> It's easiest to do that before step 2.

## Documentation
Everything else is in the **[wiki](https://github.com/ClarkLindsay/heliograph/wiki)**:
[installation](https://github.com/ClarkLindsay/heliograph/wiki/Installation) ·
[using Heliograph](https://github.com/ClarkLindsay/heliograph/wiki/Using-Heliograph) ·
[settings](https://github.com/ClarkLindsay/heliograph/wiki/Settings-Reference) ·
[updating](https://github.com/ClarkLindsay/heliograph/wiki/Updating) ·
[troubleshooting](https://github.com/ClarkLindsay/heliograph/wiki/Troubleshooting) ·
[FAQ](https://github.com/ClarkLindsay/heliograph/wiki/FAQ) ·
[development](https://github.com/ClarkLindsay/heliograph/wiki/Development)

## Disclaimers
> [!IMPORTANT]
> - **Unofficial.** Heliograph is an independent, non-commercial hobby project. It is not affiliated with, endorsed by or
>   supported by Hardcover, Goodreads (Amazon), The StoryGraph, Fable, Pagebound, LibraryThing or BookOrbit. Please don't
>   contact them for help with it. Their names are trademarks of their respective owners, used only to say what
>   Heliograph works with.
> - **It can break, and terms of use apply.** Goodreads, StoryGraph and LibraryThing are reached by unofficial means: your
>   own signed-in session and their web pages. Pagebound is reached through the API its own website uses. Any of these
>   can stop working without notice, and automated access may go against a service's terms. Making sure your use complies
>   is up to you.
> - **Your credentials** are sent only to the service they belong to. LibraryThing's sign-in puts your password in the URL
>   (over HTTPS); you can [use session cookies instead](https://github.com/ClarkLindsay/heliograph/wiki/LibraryThing).
> - **Keep it private.** The web UI is plain HTTP and listens only on your own computer by default. Don't expose it to the
>   internet without [HTTPS in front of it](https://github.com/ClarkLindsay/heliograph/wiki/Security#using-the-web-ui-from-other-devices).
> - **Built with AI.** Heliograph's code is written largely by [Claude Code](https://claude.com/claude-code), an AI coding
>   tool. Commits made with it say so. Automated tests run on every change, and the code is open for anyone to check. The
>   app itself uses no AI and sends your reading data to no AI service.
> - **No warranty.** Use it at your own risk, and keep your own exports of your reading data.

## License and credits
[MIT](LICENSE), © 2026 Clark Lindsay.

Heliograph ports the request logic, matching and settings model of **[ShelfSync](https://github.com/Lyfts/ShelfSync)**,
a KOReader plugin (MIT, © 2024 Billiam). All credit for working out how to talk to each service goes to that project.
Thanks also to [goodreads-cookie-refresher](https://github.com/Lyfts/goodreads-cookie-refresher), and to CaptainCamin's
[HardcoverSync.koplugin](https://github.com/CaptainCamin/HardcoverSync.koplugin) for the ideas behind reading stats and
similar books (no code is shared).
