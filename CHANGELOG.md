# Changelog

## 2.0.0

The biggest update so far: ranked play, the Arena, opponents at any time, and a new launcher that keeps itself up to date.

**Do you have v1.0.3 or older?** That launcher can't update itself. Download `GwentBetaLauncher.exe` from the
[latest release](https://github.com/Somnia41205/Unofficial-Gwent-Beta-0.9.24.3.432-Private-Server/releases/latest) once and open
it. It takes over your account and removes what the old launcher changed on your PC. The old one keeps working on the Community
server for now, but most of the new things need the new one.

### Playing online
- **Ranked:** a new season every month with the open beta's 21 ranks, themes and rewards, and leaderboards with regions. You
  meet players of your own rank first.
- **Arena:** draft a deck, then play until you have won nine matches or lost three. The first run is free for new accounts.
- **AI opponents when nobody is around:** casual, ranked and the Arena offer one after 45 seconds, with the same rewards. You can
  also choose to always play against the AI, or never. They play as well as people of their rank would.
- **Casual and ranked players meet** after 15 seconds without anybody in their own mode, each with the rewards of their own mode.
- **See who is online** in the game and in the launcher, challenge them, and hear when somebody is looking for a match.
- **Broken connections:** the game reconnects by itself, and you have 50 seconds to get back into the match.
- **Chat with friends,** player search by name, and 5 ore for your opponent when you send "Good game".

### More to do
- **Daily quests:** a new one every day, up to three at a time, for 40 to 80 ore each.
- **The Midwinter Hunt,** the original holiday event, every winter from 19 December to 9 January. You can switch it on for the
  whole year in the game's settings.
- **Practice:** choose your opponent, with twelve new ones and their own decks, and a stronger AI from Easy to Expert.
- **Challenges** pay their original rewards.
- **Meteorite powder** can be bought with ore.

### The new launcher
- **One program** for Windows, Linux and Steam Deck (with Proton), for playing and for hosting. The Linux way is new and
  hasn't been tried on a real Steam Deck yet, so please tell us on [Discord](https://discord.gg/vQJKnxKXG) how it goes.
- **It leaves Windows alone:** no more changes to DNS settings, certificates or GOG's service.
- **Automatic updates,** which you can switch off.
- **A sign-in code** opens your account on another PC. On your own PC you stay signed in.
- **Host your own server** with one click.
- **Copy report** collects what is needed to help you when something doesn't work.

### Fixed
- XP, level-up rewards and daily crowns are paid as in the original game.
- Crafted cards were saved as common and not premium. Existing ones are repaired.
- The profile shows the right numbers for your collection and your wins by faction.
- A draw no longer counts as a win for both players, or as a loss.
- Some matches never started, or put players together who weren't looking for each other.
- Friend invitations arrived twice.
- The game could get stuck while starting after many starts on one day.
- Portraits vanished from the board with some avatars, and some opponents couldn't be muted.

### If you run your own server
- Update it before your players update their launchers: upload `deploy/` again and run `setup_server.sh`. It makes a backup first and
  goes back to the old version if the new one doesn't start.
- **Open TCP port 8448** in your provider's firewall as well. New launchers use it.
- The server needs far less processor time and data, so a small one manages many more players. See
  [SERVER_SETUP.md](https://github.com/Somnia41205/Unofficial-Gwent-Beta-0.9.24.3.432-Private-Server/blob/main/docs/SERVER_SETUP.md).
