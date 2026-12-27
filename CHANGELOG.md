# Changelog

## 2.0.4

- Better AI opponents in casual, ranked and practice. The weakest ones in casual and ranked are a lot stronger
- Arena: AI opponents draft real decks instead of random ones, and get stronger the more you win
- The AI handles decks like Arachas Consume much better, gives up lost rounds earlier and mulligans properly
- Fixed: with a shaky connection you sometimes couldn't pick up a card until your turn ran out

## 2.0.3

- AI opponents no longer keep playing cards when you've passed and they're ahead

## 2.0.2

- Midwinter Hunt was missing for almost everyone, the last beta doesn't include its data. The launcher installs it now

## 2.0.1

- Windows Defender blocked the launcher (Wacatac.B!ml, false positive). Built differently now, otherwise the same as 2.0.0

## 2.0.0

If you're on v1.0.3 or older, download the new launcher once, the old one can't update itself. Your account carries over. The old
launcher still works on the Community server, but without most of the new stuff.

### Online
- Ranked: monthly seasons, 21 ranks, original rewards, leaderboards
- Arena: 150 ore per run, first one free on new accounts
- AI opponents in casual, ranked and Arena if nobody shows up within 45 seconds. Same rewards, can be set to always or never
- Casual and ranked players get matched together after 15 seconds, each with the rewards of their own mode
- List of online players in the game and the launcher
- Notification when someone is looking for a match
- 50 seconds to reconnect after losing connection in a match
- Friend chat and player search
- "Good game" gives your opponent 5 ore

### Single player and rewards
- Daily quests, 40-80 ore each
- Midwinter Hunt event from 19 December to 9 January, or all year if you turn it on in the settings
- 12 new practice opponents, and a better AI with difficulty levels
- Original challenge rewards
- Meteorite powder in the shop

### Launcher
- Same exe for Windows, Linux and Steam Deck (through Proton). Not tested on an actual Steam Deck yet
- Hosting is built in
- No longer touches DNS, certificates or the GOG Galaxy service
- Auto updates, can be turned off
- Sign-in codes for using your account on another PC
- Copy report button for bug reports

### Fixed
- XP, level-up rewards and daily crowns now match the original game
- Crafted cards were saved as common and non-premium (existing ones get repaired)
- Wrong collection and faction win numbers on the profile
- Draws counted as a win for both, or as a loss
- Matches that never started
- Friend invites arriving twice
- Game getting stuck on startup
- Portraits disappearing with some avatars, opponents that couldn't be muted

### Hosting
- Open TCP port 8448, new launchers need it
- To update, upload `deploy/` again and run `setup_server.sh`. It backs up the database and rolls back if something fails
- Update the server before the launchers
- Uses a lot less CPU and traffic
