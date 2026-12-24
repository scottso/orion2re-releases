# Moving saves from an older signed Mac app

This is only for people who used `v2.0.3-mac` or `v2.0.4-pre-release.0`. Those versions kept saves directly in `~/Library/Application Support/orion2re/`. The game now reads them from the `saves/` folder inside it.

1. Close the game.
2. In Finder, choose **Go → Go to Folder…** and enter `~/Library/Application Support/orion2re/`.
3. Copy `SAVE*.GAM`, `HOF.M2`, and `ORION2RE.RAC` into the `saves` folder there. If it does not exist, create it.

Settings, `user.cfg`, and mods stay where they are.
