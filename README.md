# Epic7 Assist Bot (EAB)

[English](README.md) | [한국어](README.ko.md)

EAB is a Windows desktop tool that automates repetitive tasks in **Epic Seven**. It supports the STOVE PC client and Android emulators connected through ADB.

Features include Secret Shop refreshes and purchases, Penguin purchases, Dimensional Exploration, and the Event tab (Artena's Idle Forge).

[Download the latest release](https://github.com/pelierze/EAB/releases/latest) · [Report an issue](https://github.com/pelierze/EAB/issues)

## Language support

Open the **Language** menu at the top of the app and select **English** or **한국어** (Korean). Your choice is saved across restarts and updates. This changes the app's interface; it does not change the game's language.

| Feature | English interface | Korean interface |
| --- | --- | --- |
| Secret Shop | Available | Available |
| Penguin purchases | Available | Available |
| Dimensional Exploration | Available | Available |
| Event tab | Available | Available |

Secret Shop, Penguin purchases, Dimensional Exploration, and the Event tab (Artena's Idle Forge) support Korean and English game screens. Exploration and Event automation rely on icons and screen layout rather than reading game text. Some runtime logs and diagnostic messages remain in Korean even when the app uses English.

## Download and run

1. Open the [latest release](https://github.com/pelierze/EAB/releases/latest).
2. Under **Assets**, download `EAB-v<version>.zip`, such as `EAB-v1.7.1.zip`. Use the release ZIP rather than GitHub's **Source code** downloads.
3. Extract the entire archive to a folder.
4. Run **EAB.exe** inside that folder. Keep the other files and the `_internal` folder alongside it; do not move the executable on its own.

The packaged release does not require a separate Python installation. Windows may request administrator permission when the app starts.

EAB was previously named **SecretShopBot-E7**. The included compatibility launcher keeps existing shortcuts working. When opened through an old shortcut, it creates an EAB shortcut in the same location and removes the old one only after the replacement succeeds. Running the old executable directly creates an EAB shortcut on the desktop. Running `EAB.exe` directly or using automatic updates does not create shortcuts.

## Connect the game

### STOVE PC client

1. Launch Epic Seven through STOVE and leave the game window open.
2. In EAB, set **Environment** to **STOVE PC Client**.
3. Click **Refresh Windows**, choose the game under **Epic Seven Window**, and click **Connect**.
4. Stop any running bot, then click **Resize to 1280×720** to match the expected game size. Use the game's normal windowed mode for this option.

Keep the game window open, **not minimized**, and **completely inside your monitor's display area** while the bot runs. If part of the game window extends off-screen, that area can capture as black and cause button detection to fail (covering it with another window is fine). If input does not work, use **Restart as Admin** when that button is available.

STOVE captures are normalized to a 1280×720 reference size. Other window sizes may work, but differences in aspect ratio or UI layout can affect recognition.

### Android emulator (ADB)

1. Set the emulator's resolution to **1280×720** and DPI to **240**.
2. Enable **ADB debugging** in the emulator's settings and launch Epic Seven.
3. In EAB, set **Environment** to **Emulator (ADB)**.
4. Click **Scan Devices**, select the emulator under **Device**, and click **Connect**.

If the device does not appear, check that ADB debugging is enabled and that the connection port matches the emulator's settings. You can enter the **IP Address** and **Port** manually when needed.

For multiple emulators, connect a different device to each session.

## Using the features

Open the appropriate starting screen in the game before starting a bot. Begin with a small run count to check the setup. The **Logs** panel shows progress and reasons for stopping.

### Secret Shop

1. Open the Secret Shop in the game.
2. Select the **Secret Shop** tab in EAB.
3. Set **Refresh Count** or **Skystones to Use**. Enable **Buy Friendship Points** if you also want to purchase that item.
4. Click **Start**. Use **Pause**, **Resume**, or **Stop** as needed.

The bot looks for **Mystic Medals** and **Covenant Bookmarks**, purchases them, and refreshes the shop.

To avoid spending Skystones on refreshes, enable **Free Refresh Only**. Leave the game on the shop screen. This mode checks the shop at 15-minute intervals and continues until you stop it. Item purchases still consume the required in-game currency.

### Penguin purchases

1. Open **Forest of Souls → Growth Altar** in the game and leave the Penguin purchase list visible.
2. Select the **Penguins** tab in EAB.
3. Enter the number of **Purchase Cycles**.
4. Click **Start Penguin Run**. Use **Stop Penguin Run** to stop.

The bot selects the Stigma purchase control for the Penguin Nest, chooses the maximum quantity when needed, and confirms **50/50** before purchasing. Each cycle uses Stigma; the cycle count is the number of purchase repetitions.

### Dimensional Exploration

This feature supports both Korean and English interfaces and game screens.

1. In the game, select the desired difficulty and open the exploration starting screen. You can also start from the node map if a run is already in progress.
2. In EAB's exploration tab, select a hero for each class and set the rank-up priorities.
3. Enter the target number of completed runs and review the shop and unrecognized-event options.
4. Start exploration, or use its stop control to end the run.

To take a break for another in-game task, click **Pause** and wait until the app confirms it has paused. Return the game to the ongoing exploration screen before clicking **Resume**. The bot checks the current screen before continuing. This keeps the current session in memory; it does not pause the game or preserve a resumable session after closing the app.

The bot handles recruitment, node movement, battles, and results, then repeats until it reaches the target run count. It uses the difficulty already selected in the game.

Hero choices, rank-up priorities, and the fallback-hero option are saved automatically for each session. The last configuration is restored for the same Windows user, including after automatic updates or a manual update to a new folder.

Event choices are selected randomly from detected buttons after excluding forbidden, disabled, and previously canceled choices. The bot does not read the choice text, so it may select choices with unfavorable outcomes. If it cannot recognize a screen or confirm progress, it may stop; check the logs and the game screen.

### Events (Artena's Idle Forge)

![Artena's Idle Forge starting screen](images/event/minigame/raw/event_main_eng1.png)

1. Open the **Artena's Idle Forge** main event screen in the game as shown above.
2. Select the **Event** tab in EAB and configure the options:
   - **Bag Check Interval**: How often (in minutes, default `5`) to open the bag and sell equipment.
   - **Auto-use Fever Button (Wait while resting)**: Automatically activates Fever when ready, while skipping taps if the character is resting.
   - **Auto Upgrade (Leftmost first when available)**: Opens the upgrade drawer when an upgrade indicator appears on the anvil icon and upgrades entries from left to right.
   - **Upgrade Retry After Sells**: After closing the upgrade drawer due to insufficient resources or no available upgrades, waits for this many completed bag sells before checking upgrades again (default `3`, set `0` to disable retries).
3. Click **Start Event**. Click **Stop Event** to stop.

If a full bag is detected, the bot sells items immediately without waiting for the interval. When an `N` badge appears on the anvil icon, the bot checks the upgrade drawer once before other actions; after bag sales or Fever activations, it automatically collects the top-right mission box and dismisses level-up popups.

## Updating

When an update is offered, review the release notes and choose **Update & Restart**. Select **Later** to postpone it. Running bots do not resume automatically after updating.

- **v1.5.15 and later:** automatic updates support the EAB package format.
- **v1.5.14 and earlier:** download the latest EAB ZIP and install it manually.

For a manual update, close the app, extract the latest ZIP to a **new folder**, and run `EAB.exe`. Keep the entire extracted folder together.

## Troubleshooting and issue reports

Check the connection and the current game screen first. For emulators, also check the resolution and DPI. Use **Image Test** to investigate Secret Shop recognition, and enable **Debug Mode (Detailed Logs)** when collecting additional Secret Shop diagnostics.

If a problem persists, [open an issue](https://github.com/pelierze/EAB/issues) with:

- The EAB version, interface language, and game language.
- Whether you use STOVE or an emulator; include the emulator name when applicable.
- The feature, steps to reproduce the issue, and expected versus actual behavior.
- A screenshot and the relevant logs or error-report folder.

### Automation error reports

When automation stops because of an error, EAB saves the available recent logs, last screenshot, and stop reason under **`logs/report`**. The log panel shows the report location. Normal completion and a manual stop do not create an error report. If a screenshot cannot be captured, the report contains the available logs and reason instead.

Secret Shop reports may also include before-and-after images for the last two scroll gestures in a **`scrolls`** subfolder. Some images may be missing if a capture failed or the bot stopped before the next capture. Attach the **entire report folder as a ZIP**, including `scrolls` when present.

### Startup and update errors

Open `logs` next to `EAB.exe`. If the installation folder is read-only, check `%LOCALAPPDATA%\EAB\logs`, then `%TEMP%\EAB\logs`.

- For an update failure, attach `update/updater.log` from the location shown in the error dialog. For startup errors, check `system/startup.log`.
- Automation logs are grouped by feature and session, for example `exploration/session_1/bot.log`. Gear diagnostics are in `gear`. Exported equipment stays in the separate `gears` folder.
- On launch, EAB moves old installation logs where possible. Older per-user diagnostics are copied to `legacy` and the originals are preserved.
- If updating from v1.9.0 or earlier fails, check `%LOCALAPPDATA%\SecretShopBot-E7\logs` or `%TEMP%\SecretShopBot-E7\logs`.

If Windows blocks the executable before it starts, no new startup log may be created. Include the error screen and relevant antivirus protection history in your report. Review screenshots and logs for personal information before attaching them.

## Contributing

Bug reports, feature requests, documentation improvements, and code contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for development and contribution instructions, currently written in Korean. You can submit [issues](https://github.com/pelierze/EAB/issues) in English.

## License and responsible use

The source code is licensed under the [GNU General Public License v3.0 (GPL-3.0-only)](LICENSE). When distributing modified versions or binaries, provide the corresponding source code as required by GPLv3. The software is provided without warranty. Third-party libraries and assets remain subject to their respective licenses and rights.

Check the game's terms of service before use. You are responsible for account penalties or loss of in-game currency resulting from automation.
