# Changelog

## 1.4.4 (unreleased)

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
