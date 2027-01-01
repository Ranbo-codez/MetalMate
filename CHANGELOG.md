# Changelog

## 1.5.0 (2027-01-01)

A full pass over the code to make MetalMate faster, sturdier and safer. Numbers were measured on one
Apple Silicon Mac; yours will differ.

**Faster**

- **Hardly uses the processor any more.** After every look at the board, a maths library left a thread spinning on
  each core: with a still board on screen MetalMate kept about 3.5 cores busy, which drained the battery and slowed
  the engine down. Now it's about 2% of one core. A picture that hasn't changed isn't read again, and a page without a
  board isn't searched over and over.
- **Arrows come sooner.** The first ones appear after a quick look and are updated if the engine changes its mind. In
  games against chess.com bots they came 0.7 s after the bot's move instead of 1.2 s, and 0.9 s at worst instead of 3.4 s.
- **Looks more often** (four times a second), and at once when you switch desktops.
- Reading a board takes a third of the time, finding one on a page a quarter, and working out missed moves about a tenth.
  Saving a move, opening the Games page and reopening Stats are much quicker too.

**How games end**

- **The mating move and the result are recorded.** chess.com covers the board a moment after the last move: first with
  labels on the two kings, then with a popup. MetalMate was usually too late and left the game without a result. Now it
  works the last move out from the squares that still show.
- **So are resignations, draws, and games lost on time.** The board doesn't show those, so MetalMate reads the site's
  own words, such as "Martin won by resignation", or the line beside the board on Lichess. macOS does the reading, on
  your Mac, and only the result is kept. It understands English pages.
- **A finished game on Lichess is no longer taken for another tab** (its page title changes to "Game Over").

**Sturdier**

- **A move that was another one gets put right.** If you hold a piece still over a square and then put it somewhere else,
  the record now has the move you really played. It used to keep the wrong one and note a gap.
- **Finds the right spot on chess.com from the start.** With the "Play the bots" popup over the board, MetalMate could
  settle exactly one square beside it. The grid lines still matched there, so it never noticed, and waited forever for
  a starting position or read a wrong one. It now checks that all 64 squares are board, and steps over if they aren't.
- **Finds the board again wherever it goes.** MetalMate also took small preview boards on a home page for the real one
  and, once they were gone, blamed the Screen Recording permission.
- **Other tabs have their own board.** It's found there too, and your game's own spot is remembered for when you come
  back. A board that just sits on another page, like a puzzle, doesn't end your game, and a game played there gets its
  own record.
- **A piece in the air isn't a new board.** Moving or holding a piece in the first two moves could make MetalMate learn
  the board again and start the game's record over.
- **Damaged files don't cost you anything.** Settings, engines, boards and games are written in one step and have a good
  copy to fall back on. A damaged file is put aside, not overwritten.
- **Keeps following your game** when it can't be saved (say, the disk is full), and when something goes wrong in one look
  at the board.
- **The engine comes back by itself** if it crashes or hangs, and Stockfish is found again if it moved.
- **Leela Chess Zero installs again.** Its package now needs extra libraries, which MetalMate fetches along with it. An
  update no longer removes the version you have before the new one has proved to work.
- **Recording switched on mid-game** records the whole game, not just the moves from then on.
- **Only one MetalMate at a time.** Opening a second copy brings up the first one.
- Unexpected errors are written to the log instead of vanishing.

**Safer and more private**

- **Engines are locked in.** They run in macOS's sandbox: no network, no changing files, no looking at your screen. The
  few that need more can be allowed the network and files in their ⋯ menu under Engines.
- **Downloads are checked.** Engines only come from GitHub's and Homebrew's servers, must match the published checksum,
  and can't put files outside their own folder.
- **Other programs can't inject code into MetalMate** any more (it uses macOS's hardened runtime).
- **Nothing in your Downloads folder is run by itself.** A file named "stockfish" there used to be picked up. Add it with
  *Engines → Add from file…* instead.
- **"Show in Finder" shows an engine** instead of running it in Terminal.
- **Titles of pages and windows stay out of the log.** After a restart of the Mac, MetalMate also no longer mistakes
  another app's window for your board.
- **Screen areas over a live game against people** are off too, like browser windows.

## 1.4.4 (2026-12-31, not published as a download)

- **Each site keeps its own piece shapes.** Choosing a new window carried over the last board's pieces, so
  chess.com could be read with the practice board's (knights came out as rooks). MetalMate now starts from the
  saved board that really fits, or learns the new one, and never overwrites another app's board.
- **The engine no longer quits on a misread board.** Impossible positions (four black rooks with all eight pawns)
  aren't sent to it any more.
- **Arrows stay while you hold a piece.** The dots and rings sites draw on squares you can move to are ignored;
  a ring around a piece used to make the board unreadable.
- **Switching desktops doesn't lose the board.** While a window slides in, or shrinks to a Mission Control
  thumbnail, its picture is stretched; MetalMate waits until it's still, then reads it at once. It also no
  longer goes blind for up to 6 seconds while it searches for a board again.
- **Learns new boards when you play Black.** The bot moves first then, so the starting position is gone before
  you see it. A board can now be learned up to two moves into the game.
- **Themed boards work**, such as chess.com's special bot boards with framed or textured squares.
- **Only boards are kept for diagnosis.** Pictures saved when a board can't be read no longer include pages
  without a chessboard on them.
- **Off for live games against people.** MetalMate pauses on chess.com's 2-player page and in Lichess games
  against people.
- **Arrows keep up with quick replies.** If your opponent moved while the engine was still thinking about the
  position before, MetalMate waited for it to finish first, so arrows took up to twice as long. It now stops
  the old search as soon as the board changes. The same goes for switching engines and quitting.
- **Takebacks work.** Taking moves back could leave MetalMate thinking the wrong side was to move, start a new
  game record, or record moves that were never played (a knight taken back looked like a knight moving home).
  It now steps back to the exact earlier position, and when you play something else, that replaces the moves
  you took back in the game's record.
- **Looking back through a game doesn't disturb its record.** Stepping back to an earlier position and forward
  again used to split the game into several records.
- **Saved game files are safe.** If the game library was ever reset, new games got the same numbers as old ones
  and replaced the old games' text files. MetalMate now only touches the file that belongs to the same game.
- **Test my setup cleans up after itself.** It left a text file of its practice game behind.

## 1.4.3 (2026-11-04)

Found by playing real games against chess.com's bots with MetalMate watching.

- **No more unreadable boards after a new game starts.** chess.com spins the pieces into place at the start of
  a game; MetalMate could learn the board from a frame where the pieces were sideways and then couldn't read
  it. It now learns a board only once two looks in a row agree.
- **Keeps up when the board moves on the page.** When a game starts chess.com moves the board (the player
  names appear above it). MetalMate kept reading the old spot for up to 20 seconds, so the arrows were late or
  missing. It now notices straight away that the squares no longer line up and finds the board again.
- **Switching sites works before a board is learned.** Changing from chess.com to a Lichess tab (whose board
  sits elsewhere on the page) left MetalMate looking at the old spot; it now finds the new board and learns it.

## 1.4.2 (2026-11-02)

- **Guides on chess.com (and other sites) work again.** If the board moved on the page (chess.com moves it
  when you go from the home page to a game) just as MetalMate learned it, it learned from a screenshot that
  was off by part of a square. Every piece then looked wrong, so no guides appeared ("I can see the board
  but can't read the pieces"). MetalMate now checks that a board is lined up with its squares before
  learning it, finds the board again if it isn't, and re-learns a board it can't read by itself as soon as
  it shows the starting position.

## 1.4.1 (2026-10-31)

- **Every engine installs in one click, with nothing else to install.** Downloads failed in the 1.4.0
  app with a certificate error; they now use your Mac's own trusted certificates. Leela Chess Zero and
  GNU Chess no longer need Homebrew: MetalMate downloads Homebrew's ready-made packages directly
  (checked against their published checksums), and Stockfish comes from its official release.
- **Relaunch works.** After granting Screen Recording, *Relaunch MetalMate* now reopens the app instead of
  just quitting.
- **Sharp Dock icon.** The icon no longer turns blurry while MetalMate is open.
- **No more stuck "Engine problem".** After installing the first engine, the warning in the sidebar now
  clears straight away.

## 1.4.0 (2026-10-29): first public release

MetalMate by Ranbir Dhall, now public: free for non-commercial use under the PolyForm Noncommercial
License 1.0.0, with the full source code.

### Following the game
- **No more phantom moves.** A new position has to show up in two screenshots before it counts, so a
  piece caught mid-slide is never recorded as a move (this used to make the record, and then the arrows,
  go wrong).
- **No more stuck arrows.** When MetalMate isn't sure of the position for more than a moment, it clears the
  arrows and says "Catching up…" instead of leaving old suggestions on the board. A screenshot that doesn't
  match is looked at again within a fifth of a second.
- **Faster replies.** While waiting for the opponent's move, MetalMate looks twice a second, so the arrows
  for your reply appear sooner.
- **Steadier arrows.** The helper that draws them restarts by itself if it ever stops, putting back what
  was on screen, and never holds up the rest of the app.
- Boards that are found but can't be read no longer trigger a search every few seconds; a few screenshots
  are kept automatically so the problem can be reported.
- Stockfish's memory (hash) is capped by your Mac's RAM, so a large setting can't slow the whole Mac down.

### Other changes
- MetalMate's chess rules, notation, PGN and engine communication are now its own code.
- The app no longer ships an engine of its own; Stockfish and the engines in the *Discover* tab are used.
  An engine registered by an older build is removed automatically.
- Built for Apple Silicon Macs with macOS 12 or later, and downloadable as a DMG.

## 1.3.0 and earlier

Private builds. Highlights: multiple engines and profiles with the *Discover* tab, the game library with
groups and PGN export, statistics, spoken moves, global shortcuts, a menu-bar icon and the setup guide.
