# Setting up the Drop Rate stream in OBS

Follow these steps once, in order. It takes about 45 minutes the first time. After that, going live takes about 2 minutes (step 9).

This works on **Windows** and on a **Mac**. Where a step is different, you'll see a **Windows:** line and a **Mac:** line. Using both laptops? See step 10.

You'll build five **scenes**. A scene is one screen layout you can switch to with one click:

| Scene | What viewers see |
|---|---|
| **Live** | Face cam on top, Drop Rate bar and banner, card cam below |
| **Live (no face cam)** | Card cam fills the screen, Drop Rate bar and banner at the top |
| **Starting soon** | Logo and countdown |
| **Be right back** | Logo, "Be right back" |
| **Thanks for watching** | Logo, "Thanks for watching" |

---

## 1. Gear

- **Face cam:** your laptop's webcam is fine to start with. A USB 1080p webcam on top of the screen looks better.
- **Card cam:** a second camera pointing at the spot where you show cards, either on the stand or in your hands. You can use:
  - a USB webcam on a small arm or tripod, or
  - your phone as a camera:
    - **Windows:** the **Camo** app (iPhone or Android), or **DroidCam** (Android). Install the app on the phone and the matching program on the laptop.
    - **Mac:** **Continuity Camera** (built in, iPhone and Mac signed in to the same Apple account), or **Camo**.

  Tip: if the camera can be turned on its side (portrait), do that. It fills the card area better.
- **Light:** one soft light in front of you and one over the card area. For slabs, angle the light so it doesn't glare off the plastic.
- **Sound:** the laptop microphone works. A USB microphone is a cheap, big upgrade.

## 2. Put the files on your laptop

1. Put the `DropRate-Stream` folder in your **Documents** folder:
   - **Windows:** right-click **DropRate-Stream.zip** → **Extract All…** → **Browse** → choose **Documents** → **Extract**.
   - **Mac:** double-click **DropRate-Stream.zip** in Downloads, then drag the `DropRate-Stream` folder into **Documents**.

   Don't move or rename it afterwards, because OBS will look for the files there.
2. Install the font, then close OBS and open it again:
   - **Windows:** in `DropRate-Stream\assets`, right-click **Bangers-Regular.ttf** → **Install**.
   - **Mac:** in `DropRate-Stream/assets`, double-click **Bangers-Regular.ttf** → **Install Font**.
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

Then **Settings → Output**, and set **Video Encoder** to your laptop's built-in hardware encoder. This keeps the laptop cool and the stream smooth:
- **Windows:** pick **NVIDIA NVENC H.264** if you see it. Otherwise pick **QuickSync H.264** (Intel) or **AMD HW H.264**. Use **x264** only if there's nothing else.
- **Mac:** pick **Apple VT H264 Hardware Encoder**.

Before adding cameras:
- **Windows:** close Zoom, Teams, the Camera app and anything else that might be using a camera. On Windows, only one program can use a camera at a time.
- **Mac:** the first time you add a camera, macOS asks whether OBS can use the camera and microphone. Click **Allow**. If you missed it, turn it on in **System Settings → Privacy & Security → Camera** (and **Microphone**), then reopen OBS.

## 4. The Live scene

In the **Scenes** box (bottom left), click **+** and name it `Live`. Then add the sources below in this order, using **+** in the **Sources** box. The last one you add sits on top.

### a) Card cam
1. **+ → Video Capture Device**, name it `Card cam`, and pick the card camera from the **Device** list. (On some Mac versions of OBS this is called **macOS Camera** or **Camera**.)
   - **Windows:** if the picture is dark or soft, scroll down in the same window, set **Resolution/FPS Type** to **Custom**, and choose **1920x1080**.
2. Right-click it, then **Transform → Edit Transform**, and set:
   - Position: **0** and **682**
   - Bounding Box Type: **Scale to outer bounds**
   - Bounding Box Size: **1080** and **1238**
   - Tick **Crop to Bounding Box**

### b) Face cam
1. **+ → Video Capture Device**, name it `Face cam`, and pick your face camera.
2. In **Edit Transform**, set:
   - Position: **0** and **0**
   - Bounding Box Type: **Scale to outer bounds**
   - Bounding Box Size: **1080** and **428**
   - Tick **Crop to Bounding Box**

The face cam is a short strip, and Whatnot puts your name across the top of it. Frame the camera so your face sits in the **lower half** of the strip. Check this with `&guides=1` in step 8.

### c) Drop Rate overlay
1. **+ → Browser**, and name it `Drop Rate overlay`.
2. **Untick** "Local file". In **URL**, paste the `live-overlay.html` address from step 2.
3. Set Width **1080** and Height **1920**. Click OK.

The bar, logo, LIVE badge and scrolling banner now sit over your cameras.

**On Pokémon or One Piece nights,** open the overlay's **Properties** and add one of these to the end of the URL:
- `?stream=onepiece` shows "One Piece Stream"
- `?stream=pokemon` shows "Pokémon Stream"

Remove it for a general stream.

**Your social handles:** Instagram, TikTok and YouTube are already set to **@droprateTCG**. To change one, add `ig=`, `tt=` or `yt=` to the end of the URL, for example `?yt=newname`.
Use `?` before the first option and `&` between the rest, for example `live-overlay.html?stream=onepiece&ig=yourname`.

### d) Card name (optional)
1. **+ → Text**, and name it `Card name`. Type the card's name.
   - **Windows** (the source is called **Text (GDI+)**): set Font to **Bangers**, size **52**, colour white, and **Alignment: Center**. Tick **Use Custom Text Extents** and set width **720**, height **80**. Then in **Edit Transform** set Position **130** and **704**. The name centres itself on the plate.
   - **Mac** (the source is called **Text (FreeType 2)**): set Font to **Bangers**, size **52**, white, then drag it into the middle of the dark plate just under the banner.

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

**Hotkeys:** go to **Settings → Hotkeys**, find each pop-up, and set **Show** to one key and **Hide** to another:
- **Windows:** for example **F1** to show Big hit and **Shift+F1** to hide it.
- **Mac:** the F-keys often control brightness and volume, so use number keys with a modifier instead, for example **Ctrl+1** to show and **Ctrl+Shift+1** to hide. Hotkeys only work while OBS is allowed to watch the keyboard: **System Settings → Privacy & Security → Input Monitoring → OBS** on. Each pop-up plays for about 5 seconds, then disappears by itself. Press Hide afterwards so it's ready to play again next time.

## 4b. The Live (no face cam) scene

For streams where you don't want to be on camera. Switch between this and **Live** at any time with one click.

1. Make a new scene called `Live (no face cam)`.
2. **Card cam:** in the **Live** scene, right-click `Card cam` → **Copy**. Then in the new scene, right-click the Sources box → **Paste (Reference)**. In **Edit Transform** for this scene, set:
   - Position: **0** and **0**
   - Bounding Box Type: **Scale to outer bounds**
   - Bounding Box Size: **1080** and **1920**
   - Tick **Crop to Bounding Box**

   A normal widescreen camera gets zoomed in a lot to fill a tall screen. If you use this layout often, turn the card camera on its side (portrait) and it fills the screen much better.
3. **Overlay:** **+ → Browser**, name it `Drop Rate overlay (no face cam)`, untick Local file, and paste the `live-overlay.html` address with `?layout=noface` on the end. Width **1080**, Height **1920**. You can add the same extras as before, for example `?layout=noface&stream=onepiece&ig=yourname`.
4. **Pop-ups:** in **Live**, select all the pop-ups (hold Ctrl on Windows or Cmd on Mac and click each one), right-click → **Copy**, then in this scene right-click → **Paste (Reference)**. Your hotkeys work in both scenes.

The card-name plate is left out of this layout, because the card fills the screen and Whatnot shows the item name at the bottom.

## 5. The other three scenes

For each one, make a new scene and add **one Browser source**: untick Local file, set Width 1080 and Height 1920, and tick **Refresh browser when scene becomes active**.

| Scene | URL ends with |
|---|---|
| Starting soon | `screen.html?mode=starting&mins=5` (mins = minutes on the countdown) |
| Be right back | `screen.html?mode=brb` |
| Thanks for watching | `screen.html?mode=ending` |

You can add `&stream=onepiece` or `&stream=pokemon` here too. The bottom ribbon shows @droprateTCG. To change it, add `&handle=yourname`.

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
5. When the countdown ends, switch to **Live** (or **Live (no face cam)**).
6. When you're done, switch to **Thanks for watching** for 30 seconds, then click **Stop Streaming**.

## Only one auction at a time

If you stream to TikTok or eBay at the same time later on, only run auctions on one platform. The same card must never be on sale in two places at once.

## 10. Using both laptops (Windows and Mac)

Set each laptop up once with this guide. Or copy the setup across:
1. On the finished laptop, use **Scene Collection → Export** and **Profile → Export**, and save both to a USB stick or cloud drive.
2. On the other laptop, put the `DropRate-Stream` folder in Documents and install the font (step 2).
3. Use **Profile → Import** and **Scene Collection → Import**, then select the imported ones from those menus.
4. Fix two things, because they're different on each computer:
   - **File addresses:** open each Browser source's **Properties** and change the start of the URL to this laptop's address (step 2.3). For example, `file:///C:/Users/NAME/Documents/...` on Windows becomes `file:///Users/NAME/Documents/...` on a Mac. Keep everything after the file name, such as `?type=hit`.
   - **Cameras:** open `Face cam` and `Card cam` and pick this laptop's cameras again.
5. Check **Settings → Output → Video Encoder** (step 3), because the encoders are different on each computer.
