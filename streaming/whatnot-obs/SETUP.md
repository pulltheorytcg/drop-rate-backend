# Setting up the Drop Rate stream in OBS

Follow these steps once, in order. It takes about 45 minutes the first time. After that, going live takes about 2 minutes (step 9).

You'll build four **scenes**. A scene is one screen layout you can switch to with one click:

| Scene | What viewers see |
|---|---|
| **Live** | Face cam on top, Drop Rate bar and banner, card cam below |
| **Starting soon** | Logo and countdown |
| **Be right back** | Logo, "Be right back" |
| **Thanks for watching** | Logo, "Thanks for watching" |

---

## 1. Gear

- **Face cam:** your laptop's webcam is fine to start with. A USB 1080p webcam on top of the screen looks better.
- **Card cam:** a second camera pointing at the spot where you show cards, either on the stand or in your hands. You can use:
  - a USB webcam on a small arm or tripod, or
  - your phone, using the **Camo** app (iPhone or Android) or **Continuity Camera** (iPhone with a Mac).

  Tip: if the camera can be turned on its side (portrait), do that. It fills the card area better.
- **Light:** one soft light in front of you and one over the card area. For slabs, angle the light so it doesn't glare off the plastic.
- **Sound:** the laptop microphone works. A USB microphone is a cheap, big upgrade.

## 2. Put the files on your laptop

1. Unzip **DropRate-Stream.zip** into your **Documents** folder. You'll get a folder called `DropRate-Stream`. Don't move or rename it afterwards, because OBS will look for the files there.
2. Install the font: open `DropRate-Stream/assets/Bangers-Regular.ttf` and click **Install** (Windows) or **Install Font** (Mac). Then close OBS and open it again.
3. **Get each file's address.** You'll need these later. Open `live-overlay.html` in **Google Chrome** (drag the file onto a Chrome window) and copy what's in the address bar. It looks like:
   - Windows: `file:///C:/Users/YOURNAME/Documents/DropRate-Stream/live-overlay.html`
   - Mac: `file:///Users/YOURNAME/Documents/DropRate-Stream/live-overlay.html`

   Every other file is in the same folder, so to get its address, change only the file name at the end.

## 3. Make OBS vertical

**Settings → Video:**
- Base (Canvas) Resolution: **1080x1920** (type it in)
- Output (Scaled) Resolution: **1080x1920**
- Common FPS Values: **30**

Click **Apply**. The preview turns tall and thin, like a phone.

On a Mac, the first time you add a camera, allow OBS to use the camera and microphone in **System Settings → Privacy & Security**.

## 4. The Live scene

In the **Scenes** box (bottom left), click **+** and name it `Live`. Then add the sources below in this order, using **+** in the **Sources** box. The last one you add sits on top.

### a) Card cam
1. **+ → Video Capture Device** (Mac: **Video Capture Device / Camera**), name it `Card cam`, and pick the card camera.
2. Right-click it, then **Transform → Edit Transform**, and set:
   - Position: **0** and **866**
   - Bounding Box Type: **Scale to outer bounds**
   - Bounding Box Size: **1080** and **1054**
   - Tick **Crop to Bounding Box**

### b) Face cam
1. **+ → Video Capture Device**, name it `Face cam`, and pick your face camera.
2. In **Edit Transform**, set:
   - Position: **0** and **0**
   - Bounding Box Type: **Scale to outer bounds**
   - Bounding Box Size: **1080** and **642**
   - Tick **Crop to Bounding Box**

Whatnot puts your name across the very top of the screen, so sit with your face in the middle or lower part of the face cam.

### c) Drop Rate overlay
1. **+ → Browser**, and name it `Drop Rate overlay`.
2. **Untick** "Local file". In **URL**, paste the `live-overlay.html` address from step 2.
3. Set Width **1080** and Height **1920**. Click OK.

The bar, logo, LIVE badge and scrolling banner now sit over your cameras.

**On Pokémon or One Piece nights,** open the overlay's **Properties** and add one of these to the end of the URL:
- `?stream=onepiece` shows "One Piece Stream"
- `?stream=pokemon` shows "Pokémon Stream"

Remove it for a general stream.

**Your social handles:** add them to the end of the URL as well, for example
`?ig=yourname&tt=yourname&yt=yourname`
Use `?` before the first option and `&` between the rest, for example `live-overlay.html?stream=onepiece&ig=yourname`.

### d) Card name (optional)
1. **+ → Text** (Windows: Text (GDI+); Mac: Text (FreeType 2)), and name it `Card name`.
2. Font: **Bangers**, size about **52**, white. Type the card's name.
3. Drag it onto the dark plate just under the banner.

Change the text for each card: double-click it and type. If you'd rather not, Whatnot already shows the item name at the bottom of the screen. To hide the plate, add `&plate=0` to the overlay URL.

### e) Pop-ups
For each pop-up you want:
1. **+ → Browser**, and name it after the pop-up (for example `Pop: Big hit`).
2. Untick "Local file". In URL, paste the `alert.html` address, then add the type, for example `.../alert.html?type=hit`.
3. Width **1080**, Height **1920**.
4. Tick **Shutdown source when not visible** and **Refresh browser when scene becomes active**.
5. Click the **eye** next to it in Sources so it's hidden.

| Pop-up | Add to the end of the URL |
|---|---|
| Big hit | `?type=hit` |
| Grail pulled | `?type=grail` |
| Sold | `?type=sold` |
| Follow us | `?type=follow` |

For a One Piece or Pokémon stream, add `&stream=onepiece` or `&stream=pokemon` too.

**Hotkeys:** go to **Settings → Hotkeys**, find each pop-up, and set **Show** to one key (for example F1 for Big hit) and **Hide** to another (for example Shift+F1). Each pop-up plays for about 5 seconds, then disappears by itself. Press Hide afterwards so it's ready to play again next time.

## 5. The other three scenes

For each one, make a new scene and add **one Browser source**: untick Local file, set Width 1080 and Height 1920, and tick **Refresh browser when scene becomes active**.

| Scene | URL ends with |
|---|---|
| Starting soon | `screen.html?mode=starting&mins=5` (mins = minutes on the countdown) |
| Be right back | `screen.html?mode=brb` |
| Thanks for watching | `screen.html?mode=ending` |

You can add `&stream=onepiece` or `&stream=pokemon` here too. Use `&handle=yourname` for your social handle along the bottom.

## 6. Sound

In the **Audio Mixer**, you should see your microphone moving when you talk. If you don't, go to **Settings → Audio** and choose it as Mic/Auxiliary Audio. If the cameras have their own microphones, mute them in the mixer so you don't get an echo.

## 7. Connect to Whatnot

1. In Whatnot, schedule your show and choose to stream with **OBS / streaming software**. Whatnot shows a **Server URL** and a **Stream Key**.
2. In OBS, go to **Settings → Stream**, set Service to **Custom**, and paste the Server and the Stream Key.
3. **The stream key changes for every show.** Paste the new one each time.
4. Whatnot has a **Health Check** with a **View Required Settings** button. Match those settings in **Settings → Output**. If it doesn't list a bitrate, start at **4500 Kbps**. If the stream stutters, lower it (sellers report 3500 works).

Whatnot's guide: https://help.whatnot.com/hc/en-us/articles/5497980244749

## 8. Test before your first real show

1. Add `&guides=1` to the overlay URL. This shows pink boxes where Whatnot's own buttons and chat will cover the screen.
2. Hold a card up to the card cam and frame it so the card sits **just under the name plate, in the middle**. That's the clearest spot.
3. Remove `&guides=1` again.
4. Press **Start Recording** in OBS, talk for a minute, show a card, play a pop-up, then stop. Watch the recording to check sound, framing and sharpness.

## 9. Every show

1. Open OBS and switch to the **Starting soon** scene.
2. Paste the new Whatnot stream key (**Settings → Stream**).
3. If it's a One Piece or Pokémon night, set `?stream=` on the overlay.
4. Click **Start Streaming**, then start the show in Whatnot.
5. When the countdown ends, switch to **Live**.
6. When you're done, switch to **Thanks for watching** for 30 seconds, then click **Stop Streaming**.

## Only one auction at a time

If you stream to TikTok or eBay at the same time later on, only run auctions on one platform. The same card must never be on sale in two places at once.
