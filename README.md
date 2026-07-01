# gcm2nkit

Convert GameCube ISOs to NKit ISO format. Pure Python, no external dependencies.

Native reimplementation of the [NKit v1](https://github.com/Nanook/NKit) format — no Mono, .NET, or Windows required.

## Usage

```bash
python3 gcm2nkit.py game.iso                    # Convert single file
python3 gcm2nkit.py game1.iso game2.iso         # Convert multiple
python3 gcm2nkit.py /path/to/games/             # Convert all ISOs in dir
python3 gcm2nkit.py --dry-run game.iso          # Show savings without converting
```

## What it does

NKit strips junk/padding data from GameCube disc images, typically reducing size by 20-90% depending on the game. NKit ISOs are playable in [Dolphin](https://dolphin-emu.org/) and other emulators that support the format.

## Requirements

- Python 3.6+
- No pip packages needed

## License

MIT — based on NKit v1 by [Nanook](https://github.com/Nanook/NKit).
