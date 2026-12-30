# Changelog

What changed in each release of Heliograph. Each release's notes on GitHub are taken from its section here.

## 0.14.2 (2026-12-30)

**StoryGraph is blocking automated access for now**, and that includes Heliograph. Please turn off **Settings → StoryGraph → Sync to StoryGraph** until StoryGraph allows it again, and update: earlier versions keep trying several times a day. Your other services aren't affected.

### Fixed
- A big BookOrbit library you don't sync no longer slows Heliograph down. Heliograph read all of BookOrbit's books and then left out the libraries you unticked; with tens of thousands of books that took many minutes, and syncing waited for it. It now asks only for the libraries you sync.
- A book you link by hand is sent to that service right away. Before, its status only went out once something about the book changed on Hardcover. **Books linked by hand before this version** and still missing there: open the book and press **Push current status now**.
- A book that couldn't be marked as owned, as a favorite or on a list because it wasn't on your shelves yet is tried again as soon as it's there, not hours later.

### Added
- **To do on StoryGraph**: with syncing to StoryGraph off, Home can list what changed on Hardcover since (status, progress, dates, rating, review, owned), with a link to each book and a button that copies your review. You make the change on StoryGraph and press **Done**. Heliograph doesn't contact StoryGraph for this. Turn it on under **Settings → StoryGraph**.

### Changed
- When StoryGraph restricts access ("Unusual activity detected"), Heliograph stops asking it and sends you an alert, instead of trying again at every sync. It doesn't look for a way around the restriction and doesn't try again by itself: **Settings → StoryGraph → Test login** does.

## 0.14.1 (2026-12-28)

### Added
- **Settings → BookOrbit → Your libraries**: choose which BookOrbit libraries Heliograph works with. The books of a library you untick are left alone: no ratings, reviews, Want to Read, Owned, metadata fixes, covers or shelves. The libraries you have now stay on. A library made later is off until you tick it, so a new library never reaches Hardcover by itself. BookOrbit's own sync of reading progress to Hardcover is set in BookOrbit.

### Fixed
- StoryGraph works again: since late December 2026 it answered Heliograph with a browser check, so nothing synced ("book page HTTP 403"). Heliograph now gives StoryGraph its own name instead of a browser's, and StoryGraph lets it in. Your cookies stay as they are, and what was waiting is sent.
- A BookOrbit shelf with no books that are on Hardcover no longer makes an empty Hardcover list.
- When marking your BookOrbit books as owned fails (Hardcover unreachable, say), Heliograph tries again in 15 minutes instead of 6 hours, and the log says so.
- When StoryGraph, LibraryThing, Fable or Pagebound answers with a Cloudflare browser check, Heliograph says so (**StoryGraph is blocking Heliograph**) instead of "HTTP 403" or a failed login. It leaves the service alone for a while, from 30 minutes up to 6 hours, and the other services sync as usual.
- Updates for a service that's down for more than a week are no longer missed: they're sent once it works again.
- Ratings and reviews that couldn't be copied to BookOrbit because it was down are copied later.
- The log says an update was sent only after the service took it.
- A service's login problem is no longer called fixed just because there was nothing to send to it.

### Changed
- **Alerts** cover more: books that can't be marked as owned, as a favorite or on a list; the jobs beside the sync (BookOrbit reviews, shelves, Want to Read and so on) when they keep failing; notes and quotes that aren't getting through; and many books gone from Hardcover at once.

## 0.14.0 (2026-12-23)

### Added
- **Your year in books**: every page has **Share this page**, which makes a picture of that page in its own colours. The summary is now a page of its own, after the cover wall, and is still shared as one picture. Shared pictures carry Heliograph's icon, and the most-read author page shows each of their books.
- **Your year in books → favorites**: each book appears once. Books with the same stars are ranked by whether you read them more than once that year, then by whether they're on your Hardcover Favorites list, then by the one you finished last.
- **Find edition…** is the same for Hardcover and every service. First comes the book it's linked to, marked **Yours**, with search and a box to paste a link. Below it are that book's editions, with yours marked and first, and chips that filter by Print, Audiobook or Ebook. Editions now come from StoryGraph and Fable themselves, and from Hardcover for Goodreads. On Pagebound all of a book's editions are listed. Every row shows its cover, format and other details and an **open ↗** link. **Hide editions** closes it.
- **Books → Sort**: by status, title, author, recently read, recently finished, recently added, rating or progress.
- **Hardcover → Find edition…** in a book's window on the Books tab: the most-read editions of each format, with covers and yours marked, to switch to. Status, rating, dates and reading sessions move with it.
- BookOrbit books to fix are listed in one place, Tools → BookOrbit, each book once; Settings shows how many.
- **Tools → Log → Copy** copies the lines you see, filtered or not, to paste into a bug report.
- **Books → ⊘ Skipping a service**: a filter for the books you've chosen to skip a service for.
- **Add a book a service doesn't have.** When Pagebound has no match, **Add to Pagebound** adds the book from its
  Goodreads page. **Add to Fable** makes the book from your edition's ISBN, as Fable's browser extension does.
  **Add to StoryGraph** fills in StoryGraph's own Add a book form from your Hardcover edition and sends it. In **Tools → BookOrbit**, pasting a Goodreads link under **Find on Hardcover…** adds the book to Hardcover and links it. Hardcover
  needs one more permission for that: sign in to Hardcover again.
- **Put something back from a backup.** In **Tools → Backup**, compare your Hardcover library with any day you have a
  copy of. It lists books that were removed and dates, ratings, reviews and private notes that are gone, and, folded
  away, the ones that changed to something else. Pick what you want back and press **Put back**. Nothing is written
  before that, and something that changed after you looked is left alone.
- **Your month in books.** The year in books, for one month, with its own picture to share. On the **Reading** tab, for
  this month so far or any of the last 24.
- **What should I read next?** When you aren't reading anything, Home suggests three books from your Want to Read list:
  the next one in a series you've been reading, a short one, and one that has waited a long time. **Others** shows more.
- **Rate a book when you finish it.** A book you finished in the last two weeks without a rating shows five stars on
  Home. Tap one (its left half for a half star) and the rating goes to Hardcover, then to your services. Turn it off
  under **Settings → Sync**.
- **Put your BookOrbit books on Want to Read.** Books in BookOrbit that aren't in your Hardcover library can go on your
  Want to Read there, a few at each sync, and from there to your services. Turn it on in **Settings → BookOrbit**, where
  you can see which books would go first. Books you've started, finished or rated in BookOrbit are left out, and so are
  matches that look like a different book; those are listed in **Tools → BookOrbit**, where you can fix them. Off by
  default.

### Changed
- Change your Hardcover edition of a book (here or on Hardcover) and BookOrbit's copy takes it too, so BookOrbit's own Hardcover sync doesn't put the old one back; each service is then sent the book again. Pick another edition on a service and it's sent everything at once.
- **Currently reading** on Home puts the book you read most recently first, instead of ordering by title or progress.
- Reading stats are in colour: tinted tiles, a gradient chart with the busiest months lit, and authors and genres as chips. Card titles across the app use the home page's section headings.
- **A new Want to Read never takes a book back.** If a service already has the book as started or read, Heliograph
  leaves it as it is there.
- **Goodreads' bot check on its search page no longer stops the rest.** Most books are found without that page. While
  it's blocked, only a book that needs it waits, and it's tried again at the next syncs.
- **Tools → BookOrbit questions fewer right matches.** A Hardcover book with another title counts as right when one of
  its editions has your ISBN, or the linked edition has your title, and a match you picked yourself stays. A suggestion
  from a search no longer says it's in your Hardcover library.
- **"Already on your shelves" asks less often.** The next book in a series with nearly the same title is no longer
  taken for the one you have, and picking an edition yourself settles the question.
- **More books find their match by themselves.** When Hardcover's title finds nothing, your edition's own title is tried
  ("Henry V" for "The Life of King Henry the Fifth"), and an anthology is looked for under its editor. A series or
  imprint in brackets, a split word and letters like æ no longer get in the way. "King Richard III" is no longer
  suggested for "King Richard II".
- **A book without a match is really looked for again.** The retry after six hours only happened if the book had also
  changed on Hardcover. Now a few are looked for again at each sync.
- **An edition you pick is linked.** **Use this** or **Find edition…** no longer refuses an edition the service labels
  as another language or an audiobook. You chose it, so it's linked as it is.
- **Backups keep a review's formatting**, such as paragraphs, bold and links, and the day you wrote it.

### Fixed
- Copy buttons work when Heliograph is opened over plain http, not only https.
- Fable: books its search misses are found by their ISBN.
- Pagebound: finished books now count toward Pagebound's reading goal for the year you finished them.
- When Hardcover or another service refused something, a reverse proxy in front of Heliograph could show only
  "HTTP 502". Now the reason is shown.
- **A read added after a newer one** no longer counts as the latest. Adding an older read to a book you're reading
  again could make Heliograph take that one's progress or finish date for the current one.

## 0.13.0 (2026-12-16)

### Added
- **Search settings.** Type in the box at the top of **Settings** to find a setting wherever it is. Only the ones that
  match show, with folded options opened.
- **Send all your lists.** **All my lists** under **Settings → Sync** sends every Hardcover list, including ones you make
  later, so you don't have to tick each one.
- **Your lists on every service.** Lists you send now also go to Pagebound (a shelf), Fable (a list) and LibraryThing
  (a collection you've made there), as well as Goodreads and StoryGraph. A list called **TBR** or **To Be Read** moves
  its Want to Read books from Pagebound's *Interested* shelf to its own *TBR* shelf.
- **Your BookOrbit shelves as Hardcover lists.** Pick shelves and smart shelves in **Settings → BookOrbit → Your
  shelves**, or all of them. Each becomes a Hardcover list of the same name, and goes on to your services like any
  list. A change to a shelf is sent at the next sync.
- **CAWPILE scores in your reviews.** If you rate with CAWPILE in BookOrbit 3.13.0 or newer, Heliograph can add the
  scores as the last line of your review on Hardcover and your services. Off by default: **Settings → BookOrbit**,
  under copying Personal Reviews.
- **A way to support Heliograph.** **Settings → About** has a link to buy its developer a coffee. It's optional and
  unlocks nothing: Heliograph stays free.

### Changed
- **Goodreads' browser check has its own alert.** When Goodreads wants to see a real browser, the alert says so and what
  to do, instead of "login failing". While the same page stays blocked, Heliograph waits longer between tries: 15
  minutes, then 1 hour, then 4. A new cookie ends the wait, and so does **Test login**.
- **The log says when your Hardcover sign-in renews** and how long the new one lasts (**Tools → Log**).
- **The number on the app's icon** clears when you open Heliograph. What needs you stays on Home until it's fixed.
- **A book's share card** has Heliograph's icon and name at the bottom, and its content is centred above them.
- **Your reading goal, most-read authors and genres** on the Reading page link to their pages on Hardcover.
- **Settings where you'd look for them.** The daily backup is turned on and off in **Tools → Backup**, and verbose
  logging in **Tools → Log**. What a service gets when you turn it on is at the bottom of **Settings → Services**. Only
  the progress step for the mode you use is shown. **Save settings** appears once you change something.

### Fixed
- **Fewer Goodreads browser checks.** Heliograph opened your My Books page, the one Goodreads blocks most, before
  almost every change it sent, only to pick up a form token. It now keeps that token for as long as you're signed in, and
  looks up a book's shelves on the book's own page. If My Books is blocked, everything else still syncs.
- **The weekly digest's pages read** counts every page you read that week, from your progress on Hardcover. It
  counted only the pages of books you finished, so a week spent mid-book showed 0. **Synced** is now **updates sent**:
  how many changes went to your services.
- **The reading chart's table** keeps its rows on a phone, instead of putting every number on its own line.
- **Pull down to refresh** works on iPhone, on every page of the installed app, and brings in a new version of
  Heliograph too. It didn't work on iPhone before, where the screen's own bounce took the gesture over, and it only
  refreshed Home and Books. Settings with unsaved changes aren't reloaded.
- A list named like a reading status, such as *Paused* or *Read*, is no longer sent as a list. Its books already go to
  each service's shelf for that status, and a second shelf with the same name could fight it.
- Labels in folded settings, such as **Timing and progress**, were centered on phones.

## 0.12.0 (2026-12-12)

### Added
- **Sign in with Hardcover.** Press the button in **Settings → Hardcover** and approve a short code on Hardcover: no API
  key to copy, and the sign-in renews itself. A key you've already pasted keeps working.
- **Series and author on a book's page.** Above **Similar books**, each book now shows its series in order, with what
  you've read and **Want to read** on the ones you don't have, and its author: photo, short biography and how many of
  their books are on your shelves. The series and the author's name open on Hardcover.
- **Daily backups of your Hardcover library.** Every book with all its reads, ratings, reviews, lists and notes is saved
  once a day: the last 14 days, and one a month for a year. **Tools → Backup** downloads any of them, complete (JSON) or
  in Goodreads' layout (CSV), which most book apps can import. You're told if backups stop working.
- **When you'll finish.** Books you're reading show "done around Thursday", from your pace over the last two weeks. It
  appears after a few days of reading, and stays away when the guess would be a poor one.
- **Library checkup.** **Tools → Hardcover cleanup** lists likely mistakes in your library: a finish date before the
  start, the same read or book twice, reads that overlap, and books marked Read without a finish date. Each opens on
  Hardcover, or can be marked as fine.
- **Re-reads on a book's page.** A book you've finished more than once says so ("Read twice · 2021 and 2026"), with the
  dates of each read.
- **Your other Hardcover lists.** Tick a list under **Settings → Sync** and it becomes a shelf on Goodreads and a tag on
  StoryGraph, and follows your changes.
- **Notes and quotes.** Public ones you write on Hardcover can go to your StoryGraph journal. Off by default
  (**Settings → Sync**), and only what you write after turning it on.
- **Pull down to refresh** on Home and Books in the installed app.
- **A Pride app icon.** Settings → Appearance → App icon has **Pride**: Heliograph's icon with a rainbow beam.

### Changed
- **Smoother screens.** A page shows its outline while it loads, and tabs fade in. Both respect your device's reduced
  motion setting.
- **Easier to make a Hardcover API key.** The link in Settings opens Hardcover with the permissions Heliograph needs
  already ticked.
- **Suggested books link to Hardcover.** In **Similar books** and **Next in your series**, a book's cover and title now
  open it on Hardcover, so you can read about it before adding it.
- **A release calendar for your series.** The books still to come under **Next in your series** were one line of text.
  Each now has its own calendar page with the date, a countdown, its cover, **Want to read** and **Hide series**. Where
  Hardcover has only a month or a year, that's what it shows. It folds away, and starts folded on a phone.
- **Clearer message when a browser can't turn on notifications.** Brave has them off until you allow its push service,
  and Heliograph now says which setting to change instead of "Registration failed - push service error".

### Fixed
- **A corrected finish date no longer adds a second read.** Changing the date of a read you'd already synced left both
  dates on Goodreads and LibraryThing. The read that was sent is now the one that's changed.
- **A second read no longer replaces the first one's dates.** On StoryGraph and Pagebound, adding another finished read
  on Hardcover could overwrite the dates of the read already there. It's now left alone, and the book's history says
  that the new dates weren't sent.

## 0.11.0 (2026-12-10)

### Changed
- **Easier to find your way around.** The tabs are now Home, Books, Reading, Tools and Settings. **Reading** is new
  and holds your goal, reading stats and year in books (they were on the Account page). Import, a one-time job, moved
  into **Tools → Import**. Home puts syncing first, with what you're reading and what's next in your series below,
  and a short **Getting started** list until Hardcover and a service are set up.
- **Settings in sections.** Pick Hardcover, Services, Sync, Alerts, BookOrbit, Appearance or About along the top
  instead of scrolling one long page. Services are folded away when off and open when on, each with its own on/off
  badge and **Test login**. Options most people never change are under **More options**. Long labels are now a
  short name with a hint below. One **Save settings** bar stays in view and saves every section, and it tells you
  when you have unsaved changes.
- **Email alerts: pick your provider.** Settings → Alerts has an **Email provider** list (Gmail, Outlook.com,
  Microsoft 365, iCloud, Yahoo, Fastmail, Proton, Zoho) that fills in the server, port and security and says what
  password that provider needs. **Other** lets you type them yourself.
- **Choose what each channel is for.** ntfy, the webhook and email each have a **Use … for** setting in Settings →
  Alerts: alerts and the weekly digest (as before), alerts only, or the digest only. For example, problems to your
  phone by ntfy and the weekly digest by email. **Nothing (off)** stops a channel but keeps its address and
  password, so you can turn it back on later. Each channel folds away on its own, like the services: open when it's
  on, with a badge saying what it's for and its own **Send a test alert**.
- **Better-looking emails.** Alert and weekly-digest emails are now designed in Heliograph's look instead of plain
  text: the gradient header with the app icon, a coloured badge (needs you, fixed, test, digest), and for the digest
  number tiles, book covers, progress bars for what you're reading and your goal, and a chip per service. They follow
  your mail app's light or dark mode, and they keep a plain-text copy for apps that show only text. The icon travels
  with the email, so it shows even when remote pictures are blocked; covers are Hardcover's images and show as
  lettered tiles until pictures are allowed. Everything links where it says: books open on Hardcover, each service
  opens your profile there, and the goal, Synced, Needs you and Settings parts open that page in Heliograph (alerts
  get an **Open Heliograph** button). Heliograph learns its address from where you open it; set your own under
  Settings → Alerts → More options. The app now also opens links like `?tab=reading` or `?book=12` directly.

### Added
- **Notifications from Heliograph itself.** Settings → Alerts → **Turn on for this device** sends alerts straight to
  your phone or computer, with no other app, and shows the number of open problems on the app's icon where the device
  supports it. On an iPhone or iPad (iOS 16.4 or later), add Heliograph to the Home Screen first and turn them on from
  there. Messages are encrypted for your device, so Apple's, Google's or Mozilla's push service can't read them. They
  carry alerts only unless you change **Use notifications on your devices for**. Needs an https:// address.
- **Opens without a connection.** The app shows what it last loaded, with a note saying how old it is, when Heliograph
  can't be reached. What's kept stays on that device and is thrown away when you sign out. Needs an https:// address.
- **Add a book**, on the Books tab: search Hardcover (or paste a hardcover.app link) and put a book on your Want to
  Read. On Android, long-press the app's icon for it, or share a page to Heliograph.
- **The installed app updates itself**: one left open reloads when you come back to it after Heliograph was updated.
- **App keys.** Account → Apps makes a key for each of your own apps or scripts that use Heliograph's API, shows
  when each was last used, and disconnects one at once. App keys can see and sync your books but can't change your
  password, picture, users or keys. New API for them: `/api/app/summary` (Home in one call), `/api/app/search` (find
  a book on Hardcover by text or a hardcover.app link) and `/api/app/want` (add it to Want to Read).
- **Alerts when something needs you.** Heliograph can now send a message by ntfy (your phone), email or a webhook
  (Slack, Discord and others) when a service's login fails, books keep failing, BookOrbit progress isn't reaching
  Hardcover, or syncing stops altogether, and another when it's fixed. A problem alerts only once it has lasted 15
  minutes (you can change this), so a blip never does. Set it up in **Settings → Alerts** and press **Send a test
  alert**. Home also shows current problems under **⚠ Needs you**.
- **Reading stats**, on the Reading tab, for any stretch of time (30 days, 12 months, this year, last year, all
  time or your own dates): books and rereads, pages and pages a day, hours listened, average rating, the median days
  a book took, most-read authors, genres, and a books-finished chart by month or year (with a table view). Idea
  borrowed, with thanks, from the Stats screen and its month filter in CaptainCamin's
  [HardcoverSync.koplugin](https://github.com/CaptainCamin/HardcoverSync.koplugin) (the idea only: no code is
  shared).
- **Similar books**, on each book's page: Hardcover's similar books for it that aren't on your shelves or in the
  same series, with **Want to read**. Idea borrowed, with thanks, from the "similar to this book" carousel in
  CaptainCamin's [HardcoverSync.koplugin](https://github.com/CaptainCamin/HardcoverSync.koplugin), a KOReader plugin
  for Hardcover (the idea only: no code is shared, and Heliograph doesn't talk to the plugin).
- **Weekly digest**, by the alert channels (Settings → Alerts): once a week, after 6 pm on the day you pick, what
  you finished, what you're reading, your goal's pace, what synced to each service and anything that needs you.
  **Send the digest now** sends one on demand.
- **Next in your series**, on Home: for each series you've finished a book of, the next book that's out and
  isn't on any of your shelves (novellas like #2.5 skipped, translations not suggested), plus books still to come.
  **Want to read** puts it on your Hardcover Want to Read, from where it syncs to your services; **Hide series**
  drops a series you don't want suggestions from (box sets, publisher lines, a second reading order).
- **Your year in books, any time, compared with last year.** **2026 so far** on the Reading tab opens the year
  up to today. The story and picture now say how many more (or fewer) books and pages than the year before, and a
  year still going on is compared with last year up to the same date.
- **Your reading goal on the Reading tab.** The goal you set on Hardcover, with a progress bar, how far ahead or
  behind an even pace you are, and what it takes to finish (books a month, or pages a day for a page goal).
- **A history for each book.** The bottom of a book's page lists what Heliograph sent for it to each service and
  when (status, progress, rating, review, dates, linking and edition moves), and anything that failed. A failure
  retried every cycle shows once, with a count. The last 100 entries per book are kept.

## 0.10.0 (2026-12-09)

### Fixed
- **Slow page changes on desktop.** Cards no longer blur what's behind them on wide screens. In a browser drawing
  without graphics acceleration, that blur took seconds per page; the cards look the same, as they were already
  nearly opaque. If Heliograph still feels slow on a computer, check the browser's "Use graphics acceleration when
  available" setting.
- **Settings opens faster:** the Goodreads cookie refresher's version (about a second to ask) is checked at most
  every 5 minutes instead of on every visit.
- **Fable counted a book as finished after it went back to Reading.** Fable keeps the finish date it stamped when a
  book reached the Finished list, and its year chart counts that date even once the book is on Reading again. When a
  book returns to Reading and Hardcover has no finished read of it, Heliograph now clears that date on Fable.
- **StoryGraph: books marked Read were seen as not on your shelves.** StoryGraph changed the status button on its book
  pages, and Heliograph stopped recognizing "Read" there (the other statuses still worked). An import with **Skip
  books that are already up to date** re-sent every read book to StoryGraph, removing a read book there did nothing,
  and switching a read book's edition was reported as failed even when it had worked.
- **A share card failed when its cover broke off partway through downloading.** A dropped connection mid-cover
  raised an error Heliograph didn't catch, and the card came back as an error. Now the card is made without the cover.
- **Cover downloads for share pictures kept their connections open** until Python cleaned them up (up to 150 at once
  for a year's picture). They're now closed as soon as each cover is read.

### Changed
- **The code follows one style guide:** [PEP 8](https://peps.python.org/pep-0008/) with 120-character lines, checked by
  `tools/style_check.py` in the GitHub Action. No change in behavior.

### Added
- **Your year in books.** A page-by-page look back at the books you finished in a year, from Hardcover: how many and
  how many pages (and hours listened), month by month, top genres and moods, your most-read author, favorites, records
  (longest, quickest, oldest), and the first and last book of the year, ending with a picture to share. It pops up
  once, in December for the year ending (or January for the year just ended). Close it and it's kept on the Account
  page, which can also open any other year.
- **Share card.** A *Share card* button on each book makes a tall picture to share with your friends: the cover, your
  stars, the title and author, when you finished it (or started, for a book you're reading) and the start of your
  review. A review marked as having spoilers is left off. It's made from Hardcover's data on your own server; nothing
  is posted anywhere. On a phone the card opens inside Heliograph with a *Save / Share* button to save it or send it
  to another app; a computer downloads it.
- **Start dates for books you're reading.** When a book goes on Currently Reading, Goodreads, StoryGraph, Fable and
  Pagebound get the start date of your read in progress on Hardcover, instead of stamping the day it arrived. A start
  date you change on Hardcover later follows. A re-read keeps its earlier finished reads as they are. The health check
  compares these start dates too.
- **Health check** (Tools → Health check, the first section). Reads what Goodreads, StoryGraph, Fable, Pagebound and
  LibraryThing hold for every book linked there and compares it with Hardcover: shelf, rating, and the start and
  finish dates of finished books. Each difference is listed under its book; tick the ones to put right and press
  **Fix**: they're sent from Hardcover again and read back to confirm. A difference Heliograph can't send (a finish
  date on a service for a book Hardcover has none for) is listed for you to fix there. Nothing changes until you
  press Fix.
- **A book marked Read waits 10 minutes before it goes out** (Settings → Sync behaviour → *Wait before sending a book
  marked Read*; 0 sends it at once). Put back to Reading in that time, a slip never reaches your services: no read
  added on StoryGraph, no rating sent. Its rating and dates wait with it. **Push to all services** and Import
  don't wait.
- **Pagebound: your rating is read back**, so an import with **Skip books that are already up to date** and the
  health check both see a wrong or leftover rating there. Your ratings come from one pass over your reading list,
  kept for 10 minutes.
- **Read dates changed later on Hardcover are sent.** Until now a book's dates went out only when it was marked Read,
  so a start or finish date corrected afterwards needed an import. Heliograph now remembers the dates it sent, checks
  your finished books once an hour, and re-sends the dates of a book whose dates on Hardcover have changed. Dates that
  were already there when you update count as sent: nothing is re-sent on the first run.
- **A rating taken off on Hardcover is taken off your services.** That includes a book that was Read with a rating
  for a moment and then put back to Reading. Pagebound: the rating is removed unless its review has text (a written
  review is never deleted). Goodreads and StoryGraph: the stars are cleared and the book is read back; if the rating
  is still there, the log says to remove it yourself. Fable can't remove a rating from here, so the log says so.
  BookOrbit already did this.
- **StoryGraph gets your start and finish dates.** A book marked Read is given Hardcover's dates for the read, through
  the read's own "edit read dates" form on StoryGraph. Before, StoryGraph kept the day the book was marked Read and
  no start date. Heliograph only ever edits a read that is already there: it never adds one. If StoryGraph or Fable
  won't take the dates, the book is still marked Read and its rating still goes: the log has a warning.
- **Import fills in missing start dates on Pagebound and StoryGraph.** With **Skip books that are already up to date**
  on, an import now compares the start date on both (and the finish date on StoryGraph) and re-sends only the books
  where one differs. Pagebound already got both dates when a book was marked Read; books shelved before that had none.
- **Fable gets your start and finish dates.** A book marked Read is sent with Hardcover's dates for the read, the way
  Fable's own "Edit read dates" sends them. Before, Fable only had the day the book reached its Finished list, and no
  start date at all, so its year chart could put a book in the wrong month or leave it out. To fill in books already
  on Fable, run **Import** for Fable with **Skip books that are already up to date** on: it now compares both dates
  and re-sends only the books where one differs. Tick **Preview only** first to see the list.
- **BookOrbit cover shapes** (Tools → BookOrbit → Cover shapes): makes every audiobook cover square and gives every
  ebook cover one shape, so e-readers and BookOrbit's grids show tiles of one size. The ebook shape is the one most of
  your covers already have, unless you set one (such as 2:3). A cover that's close is stretched slightly; one further
  off keeps its artwork whole and gets blurred bars made from the cover. **Check covers** lists what would change, and
  nothing changes until you press **Reshape them**; each original is saved in Heliograph's data folder first. The same
  thing runs on its own, without Heliograph: `python heliograph/covershape.py --url ... --key ...` (needs `requests`
  and `pillow`). Heliograph's image now includes Pillow for this.
- **Slow requests are logged:** any web request taking over half a second, with its path and time.

## 0.9.0 (2026-12-05)

### Security
- **Creating the first account needs a setup code** from Heliograph's log (`docker logs heliograph`, the line with
  "Setup code"). There's a new one at every start until the first account exists, and it works once. Before, opening
  Heliograph as `localhost` was enough, but that came from the request's Host header, which anyone who could reach
  the port could fake. Your pre-0.4 web password still works as the setup code; `HELIOGRAPH__web__allowed_hosts` is
  no longer used.

### Added
- **BookOrbit: half-star ratings.** With BookOrbit 3.12.0 or newer, a half star on Hardcover is copied to BookOrbit
  as it is. Before, its rating was left blank, because BookOrbit's own Hardcover sync sent the rounded whole star back
  over yours (BookOrbit bug #2451, fixed in 3.12.0). Quarter stars are still left blank: BookOrbit takes half steps.
- **BookOrbit: Personal Reviews to Hardcover** (Settings → BookOrbit, off by default). BookOrbit's own Hardcover
  sync sends ratings but not reviews; with this on, a Personal Review you write or change in BookOrbit is copied to
  Hardcover every hour, and from there to your other services. With BookOrbit's *sync on rating change* on and
  *Copy your Hardcover star ratings and reviews into BookOrbit* off, BookOrbit leads for both ratings and reviews.
- **BookOrbit: progress stuck on its way to Hardcover.** Heliograph checks this hourly. When BookOrbit says it sent your
  reading progress but Hardcover is still behind, the Dashboard and the log say which books. The cause is BookOrbit
  writing to a Hardcover read that was deleted (BookOrbit bug #2362). The wiki's BookOrbit page explains the fix.
- **About** card at the bottom of Settings: the Heliograph version and the Goodreads cookie refresher's, each with the
  latest version on GitHub (checked at most every 6 hours). The refresher's running version shows once its `/health`
  reports one; until then the card shows its latest release.

### Fixed
- **Signing in did nothing** (the fields cleared and the page reloaded) in builds from `main` after 0.8.1: a typo in
  the sign-in page's script stopped it from running in every browser. No release had it. The tests now syntax-check
  every page script.
- **Covers browsers can't show** (Hardcover has a TIFF for some editions) are replaced with the book's own cover.
- **Linking books to your own shelves** accepts an entry with the same author and the same title apart from a subtitle
  or series tag, as long as it's the only entry on your shelves that fits and no other book wants it. Before, such
  books fell through to a search in Link everything, which could link another edition than the one you'd shelved.
- **A book linked to an edition that isn't on your shelves** (Link everything's search could pick one) moves to
  the entry that is, when one fits by the same rules, whenever Link everything or the editions check reads your
  shelves. Books you linked by hand are left as they are.
- **Shelf linking uses ISBNs from your other services.** Hardcover often has no ISBN for a book, but your Goodreads
  (or other) entry for it usually does. Link everything now uses those ISBNs when matching on the other services,
  which also finds books listed there under another title.
- **Two books linked to the same entry** are matched again; if one of them you linked by hand, it keeps the entry. Any
  that still share one are named in the log.
- **Authors with initials** match however they're written: "TJ Klune" and "T.J. Klune", "JRR Tolkien" and
  "J. R. R. Tolkien".
- **Owned and favorites lists:** a book a service won't mark is tried again after 6 hours instead of every cycle.
  Relinking it tries again at once. On Goodreads, the warning says when the book isn't on your shelves (Goodreads
  only marks a shelved book as owned).
- **Link everything and shelf linking now use your Hardcover ISBNs.** The books Heliograph keeps had none stored,
  so both searched by title only. Their editions' ISBNs are now read first, 100 books per Hardcover request.
- **A service that's busy** (a long Goodreads job, say) no longer puts a book's owned/favorites change off for
  6 hours. It's tried again on the next cycle.
- **ISBN lookups check the ISBN.** On Fable, and in Goodreads' search-page fallback, the first result was linked even
  when it was another book. Now a result is used only if it carries that ISBN (either the 10- or 13-digit form).
- **ISBNs in either form** count as the same in smart matching (an ISBN-10 on the service, an ISBN-13 on Hardcover).
- **Volume numbers**: words that merely end in "no", "book" or "part" ("Casino 3", "The Notebook 2") were read as a
  volume number, which could keep the right book from matching.
- **Goodreads**: one bot check on the faster `.xml` book page no longer turns it off until a restart. It takes three
  in a row. Books on your Paused and Did-not-finish shelves are read back with those statuses.
- **StoryGraph**: a status or progress update that StoryGraph sent to its sign-in page counted as done. It's now an
  error, and the update is retried.
- **About card**: says a newer version is out only when it really is newer (not for a build ahead of the latest
  release).
- **BookOrbit** libraries are read to the end even if BookOrbit doesn't send a total.
- **Fable** reads every page of your lists when looking for its shelves and your Favorites list (it read the first
  20 and 50).
- **LibraryThing** doesn't add a reading row for a finish date it already has on an earlier read.
- **Robustness**: a malformed ISBN, an error page in place of JSON (Fable/Pagebound sign-in, Pagebound waking up),
  a bad number or a non-object body sent to the web API (now a 400, not a server error), and two threads updating the
  same link at once no longer cause errors or lost changes. Links in the web UI only ever open web addresses.

## 0.8.1 (2026-12-04)

### Fixed
- **Linking a Fable book by its link** works for books Fable's search doesn't know: Heliograph reads the book's id
  from its fable.co page instead.

## 0.8.0 (2026-12-04)

### Changed
- **The desktop looks like the phone app:** the starry background, frosted-glass header and cards, rounded pill
  buttons, a tab bar with icons, a large page title (the greeting on the Dashboard) and books listed as cards. The
  layout stays made for a wide screen.

### Added
- **Link everything** (Tools → Linked editions): links every book not yet linked on each service you sync to, such as
  books still marked "recorded" since a service's first run. Your shelves there first, then a search for the rest.
  It only links; nothing is sent.

### Fixed
- **Tools → Linked editions** no longer counts books it couldn't check as wrong editions. They're listed apart under
  "Couldn't check", per service, and a service that fails three books in a row (Goodreads' bot check, say) is left
  for the rest of the run instead of failing every remaining book.
- **Goodreads** gets its security token from My Books instead of the homepage, which Goodreads' bot check challenges
  far more often.
- **Goodreads' bot check (WAF challenges) no longer stalls syncing.** Goodreads challenges single requests once
  traffic has run for a while, and the next request a few seconds later goes through with the same cookie. The cookie
  refresher handed back the same bot-check token, so asking it didn't help, and a second challenge on the retry paused
  Goodreads for 15 minutes and failed the rest of the job. Now Heliograph waits and sends the same request again
  (after 10 s, 30 s, then 60 s), spaces Goodreads requests further apart for a while (up to 20 s, easing back as
  requests get through), and only then asks the refresher and pauses Goodreads.
- **Goodreads book pages** load from their `.xml` address, which serves the same page and which the bot check rarely
  challenges. Book pages are most of what Heliograph loads there (the editions check, matching and read-backs). If
  Goodreads ever stops serving it, Heliograph goes back to the plain page by itself.
- **Goodreads searches** for a book's first try and for ISBNs go to Goodreads' autocomplete (what its search box asks
  as you type): a little JSON instead of a page, and rarely challenged. An ISBN hit counts only if the book page shows
  that ISBN. Later searches for the same book, and Find edition…, still use the search page, which lists more results.
- A Goodreads request retried after a challenge or a cookie refresh lost its search terms, page number or form data.
- Heliograph no longer keeps and replays Goodreads' 5-minute `jwt_token` cookie, which every book page sets (the
  cookie refresher and the KOReader plugins drop it too).
- The Books tab's status and filter menus apply as soon as you pick one; Search is only needed for typed text.
- On a phone, closing a book no longer leaves the book above it highlighted on the Books tab.

## 0.7.0 (2026-12-02)

### Added
- **A new icon, and a choice of icons:** Heliograph's icon is now **Flash**, a gold sun sending a Morse beam. Under
  **Settings → Appearance → App icon** you can pick another instead (Classic, the icon until now, or Morse corona,
  Sync sun, Rising page, Signal H or Beacon) for the header, the browser tab and the home screen. Saved with your
  account, so all your devices match. Your own `icons/heliograph.png` still replaces the default.
- **Book covers** on the Books tab and in Tools → BookOrbit, on by default (**Settings → Appearance → Book covers**
  turns them off). Hardcover covers come with your library, so they cost no extra requests; books already stored get
  theirs on first view, in one request per page. BookOrbit covers come from your BookOrbit, through Heliograph.
- **Currently reading** on the Dashboard: your books in progress as a shelf of covers with their progress, between
  the summary and the services. Click one to open it.
- **Profile pictures:** set one under **Account** (or **Users**, for the admin). It shows on your account button,
  in the menu and in the admin's user list.

### Fixed
- **On a phone, links open in the service's app** where the app takes them: Goodreads and Hardcover, and Fable
  (on phones, Fable links switch to the app link fable.co's own "Open in app" uses, which opens the app at the
  book; without the app it goes to the App Store). The Hardcover link
  carries the real address instead of a hop through Heliograph, which can stop the app opening. StoryGraph,
  LibraryThing and Pagebound links still open in the browser: their apps don't claim their web addresses.
- **Fable: "open ↗"** now works, on the book view and in *Find edition…*, like the other services. Fable's page
  address can't be built from its id, so Heliograph looks it up the first time you click and remembers it. If Fable
  is busy it asks again, and if it still can't you see Fable's error rather than "no page". A book Fable no longer
  has (it sometimes replaces an entry with a new one) says so, and to link it again with *Find edition…*. Pasting a
  Fable link for a book with no ISBN (they end in a Fable code instead) now links it too.
- **An upload that's too big** now gets a clear "too large" message instead of a broken connection on Linux servers.

### Changed
- **New look:** light and dark themes to match BookOrbit's, with neon blue and purple accents, glowing highlights on
  hover and focus, and a matching sign-in page. It follows your device's light or dark setting; **Settings →
  Appearance** can fix it to Light or Dark instead (remembered per browser).
- **Its own look:** Space Grotesk for text and JetBrains Mono for numbers and the log (both bundled, so nothing is
  loaded from elsewhere), the logo's sun-gold as a signal accent, section headings drawn as Morse dots and dashes, and
  a status light by *Last cycle* that blinks while a sync runs.
- **On phones:** a floating glass tab bar at the bottom (it shrinks to two round buttons while you scroll down), a
  large page title with your account menu (and Sign out) behind the round button, swipeable service cards, book rows
  as cards, pop-ups that slide up from the bottom, and bigger touch targets.
- **Dashboard:** the counts (books, examined, pushed, next sync) are shown in a stats card.
- **The log moved to Tools → Log**, out of the Dashboard's way. It updates live and can be filtered, or narrowed to
  warnings and errors.

## 0.6.6 (2026-11-30)

### Added
- **No second copies.** Before Heliograph adds a book to a service, it checks whether you already have that book there
  as another entry (another edition you added yourself, say). If you do, it doesn't add it: the book shows **Already on
  your shelves as …** with **Use this** to link your entry instead, or press **Push current status now** to add it
  anyway. Works on Pagebound now; other services can follow.

### Fixed
- **Pagebound dates:** a finished book now gets Hardcover's start date as well as its finish date. Pagebound keeps
  them on the read itself, which Heliograph now reads too, so a finish date already there isn't re-sent.
- **Mark as owned** no longer reports "Hardcover didn't add the book to your Owned list" for books it did add: it now
  gives Hardcover a few seconds to show a new entry before calling it a failure.

## 0.6.5 (2026-11-27)

### Added
- **Favorites sync** (on by default): books on your Hardcover **Favorites** list go to StoryGraph's favorites, your
  Fable **Favorites** list, and a **favorites** shelf on Goodreads and Pagebound (made the first time a book goes on
  it; the Goodreads shelf name is a setting). Take one off the list and it comes off where Heliograph put it, never
  where you did. Turn it off with **Settings → Sync favorites**.

## 0.6.4 (2026-11-27)

### Added
- **Progress that goes backwards waits for you.** If Hardcover says you're further back in a book you're still reading
  (an app that reset its position, say), Heliograph doesn't send it. The book is flagged: a banner on the Dashboard,
  **↩ Progress went back** in the Books filter, and on the book itself **Yes, send it** or **No, keep my services'
  progress**. Starting a re-read isn't counted, and the book's status and rating still sync as usual.
- **Owned books sync** (on by default): books on your Hardcover **Owned** list are marked as owned on Goodreads
  ("I own a copy of this edition"), StoryGraph and Pagebound. Take one off the list and it's unmarked, but only
  where Heliograph marked it: a book you marked owned on a service yourself is left alone. Nothing else about the
  book changes, and Fable has no way to mark a book as owned. Turn it off with **Settings → Sync owned books**.
- **Tools → BookOrbit → Mark as owned:** your BookOrbit books are copies you own, so Heliograph can add each one
  that's in your Hardcover library to your Owned list and mark it as owned on your services. A new setting under
  **Settings → BookOrbit** does the same for books you add later (off by default).

### Fixed
- **Switching between the audiobook and the ebook** no longer compares a percentage with a page number. Before, going
  from page 50 to 10% of the audiobook looked like a big jump and was sent; now both are compared as percentages.

## 0.6.3 (2026-11-25)

### Fixed
- **Tools → BookOrbit:** when your Hardcover library has a book under a different Hardcover record (Hardcover often
  has several), the scan uses your library's record instead of linking another one. BookOrbit's own sync would
  otherwise add the book to your Hardcover library a second time. If the two are only a subtitle apart, it asks
  you under *Needs a look* instead of deciding.

## 0.6.2 (2026-11-23)

### Fixed
- The log no longer says "Some updates failed; keeping the Hardcover window open" after every sync when review
  syncing is off. Nothing had failed and nothing was held back; the warning was wrong (since 0.6.0).

## 0.6.1 (2026-11-22)

### Changed
- A new **Tools** tab holds the occasional jobs, out of the way of everyday syncing:
  - **Hardcover cleanup** (was the Hardcover tab);
  - **Linked editions** (was on the Import tab);
  - **BookOrbit** (was the BookOrbit tab).
- **Settings:** BookOrbit is the last section, folded away until you set it up.
- README: the core sync comes first; the optional tools are gathered in one section.

## 0.6.0 (2026-11-22)

### Added
- **Review syncing** (off by default): your Hardcover reviews go to Goodreads, StoryGraph, Fable and Pagebound,
  spoiler flag included. A different review you wrote on a service yourself is kept unless you choose otherwise.
- **Smart matching:** better at telling the right book from box sets, other volumes and other editions, and it learns
  from the links you fix by hand.
- **BookOrbit** (optional):
  - Gets every BookOrbit book onto the right Hardcover book and edition, with suggestions, Hardcover search and
    pasted links.
  - Copies your Hardcover star ratings and reviews into BookOrbit.
  - Switches an unread audiobook to the ebook edition when you add the ebook.
- **Books tab:** a link to each book on Hardcover.
- **Fable:** link a book by hand with its link or id.

### Fixed
- **Hardcover's daily request limit:** Heliograph stops and says when the limit resets, instead of retrying for hours.
- **Goodreads:**
  - A finished read is sent with its real start date.
  - Shelving a book no longer adds an extra read.
- **Check editions:** books recorded at the first run are linked first.

## 0.5.0 (2026-11-22)

### Added
- **Hardcover tab:** fills in reading dates that a Goodreads import left out of Hardcover, only when you press Apply.

### Fixed
- **Finish dates:**
  - The latest finished read is used.
  - A finish date is never made up.
- **Fable and Pagebound:** ratings you'd already given can be changed.
- **Fable:**
  - String ratings are read correctly.
  - A removal is given a few seconds to show.

## 0.4.2 (2026-11-22)

### Changed
- Audiobook progress is synced as a percentage.

## 0.4.1 (2026-11-22)

### Added
- **Dashboard:** the service icons open your profile on each service.
- **Settings:** the Hardcover icon links to your @username page straight away.

### Fixed
- `--reset-password` keeps the account name.

## 0.4.0 (2026-11-22)

### Added
- **Multiple users:**
  - Accounts, a sign-in page and invite codes.
  - The Goodreads cookie refresher handles several accounts, and others can share the admin's.
- **Home Screen icon** for iPhone and Android.

## 0.3.0 (2026-11-21)

### Added
- **Editions:**
  - Links editions in your preferred language (a new setting, English by default).
  - The format follows your Hardcover edition: audiobooks if you listened, print or ebook if you read.
- **Linked editions (Import tab):** checks every linked book and fixes the ones on the wrong edition.
- **Hardcover editions (Import tab):** switches books on an edition that isn't in your language, only when you press
  Apply.
- **Removing books** (off by default): a book removed from Hardcover can be removed from your services too. Removals
  are verified, and more than 5 at once wait for your confirmation.

### Fixed
- **StoryGraph:**
  - Finds the entries it missed on books you'd finished.
  - Moves a wrong edition with its own "switch to this edition".

## 0.2.0 (2026-11-21)

### Changed
- One lock per service: a Goodreads challenge no longer holds up the other services.
- **Fewer Goodreads challenges:**
  - A steady gap between requests.
  - Fewer page fetches.
  - A cool-down after a challenge the refresher can't clear.
- **Pagebound:**
  - Better search.
  - Link a book by pasting its URL or id.
- **Matching:** co-written books and subtitles are handled better.

## 0.1.0 (2026-11-21)

- First release.
