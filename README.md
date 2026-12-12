<p align="center"><img src="heliograph/logos/flash.svg" width="96" alt="Heliograph icon"></p>

<h1 align="center">Heliograph</h1>

<h3 align="center">One update. Every bookshelf.</h3>

<p align="center">Update a book on <a href="https://hardcover.app">Hardcover</a>, and your other shelves follow.</p>

<p align="center">
<a href="https://github.com/ClarkLindsay/heliograph/wiki">Wiki</a> ·
<a href="https://github.com/ClarkLindsay/heliograph/releases">Releases</a> ·
<a href="CHANGELOG.md">Changelog</a> ·
<a href="https://github.com/ClarkLindsay/heliograph/issues">Issues</a>
</p>

https://github.com/user-attachments/assets/d3a25816-35db-404a-8d11-4b610b5c6ee9

Heliograph is a small self-hosted app that copies your reading from Hardcover to **Goodreads, StoryGraph, Fable,
Pagebound and LibraryThing**.

- **Syncs** status, progress, dates, ratings, reviews, favorites and owned books, as far as each service supports them.
- **One way:** syncing only reads Hardcover and never changes it.
- **Nothing is sent by surprise:** every service starts off, and you can preview an import before it runs.
- **More than syncing:** reading stats, your year in books, alerts when something needs you, and optional
  [BookOrbit](https://github.com/ClarkLindsay/heliograph/wiki/BookOrbit) support.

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
- **Unofficial.** Heliograph is an independent, non-commercial hobby project. It is not affiliated with, endorsed by or
  supported by Hardcover, Goodreads (Amazon), The StoryGraph, Fable, Pagebound, LibraryThing or BookOrbit. Please don't
  contact them for help with it. Their names are trademarks of their respective owners, used only to say what
  Heliograph works with.
- **It can break, and terms of use apply.** Goodreads, StoryGraph and LibraryThing are reached by unofficial means: your
  own signed-in session and their web pages. Pagebound is reached through the API its own website uses. Any of these
  can stop working without notice, and automated access may go against a service's terms. Making sure your use complies
  is up to you.
- **Your credentials** are sent only to the service they belong to. LibraryThing's sign-in puts your password in the URL
  (over HTTPS); you can [use session cookies instead](https://github.com/ClarkLindsay/heliograph/wiki/LibraryThing).
- **Keep it private.** The web UI is plain HTTP and listens only on your own computer by default. Don't expose it to the
  internet without [HTTPS in front of it](https://github.com/ClarkLindsay/heliograph/wiki/Security#using-the-web-ui-from-other-devices).
- **Built with AI.** Heliograph's code and documentation are written largely by
  [Claude Code](https://claude.com/claude-code), an AI coding tool, directed by Clark Lindsay, who decides what gets
  built and released. Commits made with it say so. Automated tests run on every change, and the code is open for anyone
  to check. The app itself uses no AI and sends your reading data to no AI service.
- **No warranty.** Use it at your own risk, and keep your own exports of your reading data.

## License and credits
[MIT](LICENSE), © 2026 Clark Lindsay.

Heliograph ports the request logic, matching and settings model of **[ShelfSync](https://github.com/Lyfts/ShelfSync)**,
a KOReader plugin (MIT, © 2024 Billiam). All credit for working out how to talk to each service goes to that project.
Thanks also to [goodreads-cookie-refresher](https://github.com/Lyfts/goodreads-cookie-refresher), and to CaptainCamin's
[HardcoverSync.koplugin](https://github.com/CaptainCamin/HardcoverSync.koplugin) for the ideas behind reading stats and
similar books (no code is shared).
