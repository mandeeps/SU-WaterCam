# Installing a HazMapper Unit at Its Site: Step by Step

**Who this is for:** anyone installing a HazMapper unit, including people who have
never used a command line. Every step says what to do, what you should see, and
what to do if you see something else. You type (or paste) a few commands; each one
is given in full.

**What it covers:** everything from packing the kit to driving away from the site.
The unit itself is prepared beforehand by the technical team (see
[Part 0](#part-0-what-the-technical-team-does-before-the-trip)); you don't need to
do any of that, but check that it was done.

**The technical version** of the same procedure, with the reasons behind each
step, is [FIELD_DEPLOYMENT_GUIDE.md](FIELD_DEPLOYMENT_GUIDE.md) (Phase 2). If the
two ever disagree, ask the team.

---

## How the installation works, in one paragraph

A HazMapper unit is a weatherproof box with a camera, a small computer (a Raspberry Pi),
a power-timer board (the Witty Pi) that switches it on and off on a schedule, and
radios (LoRa, cellular, sometimes Wi-Fi) to send its readings. At the site you
connect your laptop to the unit through your phone's hotspot and run one program,
`field_setup.py`. It walks you through 13 numbered steps, checks each one, and
tells you plainly whether it passed. When it finishes, you make one last check
that the unit can send data on its own, close the box, and leave.

**Plan for about 1 hour on site, plus the time to mount the unit, and do it in
daylight.** The compass calibration, the reference photo and the first capture
all need light. Start no later than **2 hours before local sunset** (the unit
sheet gives the latest start time).

This guide's own sections are lettered (A to J). The setup program's steps are
numbered (Step 0 to Step 11), and the headings for them use the same numbers.

---

## Part 0: What the technical team does before the trip

You don't do these steps, but before you leave, ask the team to confirm each one
(a "yes" for every line). If any line is "no", the unit isn't ready to go.

- [ ] The unit is on the current software release and its **readiness report**
      (`tools/readiness_check.py`, run at the bench) shows no FAIL.
- [ ] The gyroscope and accelerometer (IMU) are **calibrated indoors**. Only the
      compass is calibrated at the site; the program refuses to do it otherwise.
- [ ] The unit's **site settings** are on it: the magnetic declination for the
      site, and which way it will send data (LoRa, cellular, or both).
- [ ] **The project's setup hotspot is saved on the unit** (its name and
      password are on the unit sheet; you set your phone's hotspot to match),
      and your laptop can log in to the unit (see section C). Test this at the
      office, not at the site.
- [ ] **Old Wi-Fi networks are removed** from the unit (home, office, guest), so
      only the setup hotspot and the site's own Wi-Fi (if there is one) are saved.
- [ ] The unit is left in **pre-deployment mode**: it stays switched on when it
      gets power (recovery boot off; the setup program turns it back on at the
      end) and doesn't run its capture schedule until you finish setup.
- [ ] The **hardware work and calibrations** planned for the unit are done at the
      bench (radio board power and firmware, compass, camera), or the team has
      decided to skip them for now. There is no time for them at the site.
- [ ] The **power wiggle test** passed at the bench (`tools/field_setup.py --step
      wiggle`: 60 s of tugging the power cable and tilting the box with no restart
      or dip). It is no longer a step at the site.
- [ ] The unit uses the **water detection model** the team chose for it (ask
      which one).
- [ ] Someone with a **dashboard account that can change settings** will be
      reachable by phone during the install, or that's you (you'll set the wake
      schedule in Part 3).

The team fills in a **unit sheet** for you (the template is at the
[end of this guide](#unit-sheet-filled-in-by-the-team)). Bring it.

---

## Part 1: Before the trip

### A. Pack the kit

- [ ] The unit, its solar panel and battery, and all cables.
- [ ] Mounting hardware for the pole or wall (brackets, clamps, bolts, zip ties)
      and the tools for it.
- [ ] Sealant or self-amalgamating tape for the cable entries.
- [ ] A laptop, fully charged.
- [ ] A phone with a hotspot and a compass app, fully charged, plus a power bank.
- [ ] A tape measure (for the mounting height).
- [ ] An angle (inclinometer) app on your phone, for the angle the camera
      points down. On an iPhone, the Measure app's Level works; on Android,
      install one before you go.
- [ ] The unit sheet, printed.
- [ ] The **serial adapter** (a small USB cable with loose wire ends). You will
      probably not need it, but if the laptop can't reach the unit, the team can
      talk you through using it. Connect it only with the unit switched off, and
      **unplug it as soon as the laptop can reach the unit**: left connected, it
      can stop the timer board and the sensors from answering.
- [ ] Optional: an RTK GPS receiver, if the team asked you to survey the site.

### B. Set up your phone's hotspot

Set the hotspot's **name and password exactly** as on the unit sheet, including
capital letters. The unit only joins a network whose name and password it
already knows. Any phone works:

- **iPhone:** the hotspot's name is the phone's name: Settings, General, About,
  Name. Set the password in Settings, Personal Hotspot, Wi-Fi Password, and turn
  on **Maximize Compatibility** there. Change the name back after the install
  if you like.
- **Android:** in Settings, find the hotspot (often under "Network & internet"
  or "Connections") and set its name and password. If there is a choice of
  security, pick WPA2 (or "WPA2/WPA3").

Don't write the name or password anywhere else (chats, documents, photos of the
unit sheet).

### C. Set up your laptop (once)

1. Install **Tailscale** (tailscale.com/download) and sign in with the account
   the team gives you. This is how your laptop finds the unit.
2. Open a **terminal**:
   - Windows: press the Windows key, type `PowerShell`, press Enter.
   - Mac: press Cmd + Space, type `Terminal`, press Enter.
   - Linux: open "Terminal" from the applications menu.
3. Test the login at the office with a unit that is switched on (the team will
   tell you which). Type the line below, using the unit's name from the unit
   sheet, and press Enter:

   ```
   ssh pi@ufo-01-01-NNN
   ```

   The first time, it asks `Are you sure you want to continue connecting?`: type
   `yes` and press Enter. You should then see a line ending in `$`. That is the
   unit's command line. Type `exit` and press Enter to leave it.

   If it asks for a password, the team hasn't set up your login yet: ask them
   before the trip. Don't write the password into any chat or document.

### D. Check the dashboard login

Open the dashboard address from the unit sheet in the phone's browser and log
in. You'll use it on site to see the unit's readings.

---

## Part 2: At the site, before mounting

### E. Pick the spot

- The camera must see the area to watch (the stream, the street, the low ground),
  with nothing in the way.
- The solar panel needs open sky to the south, with as little shade as possible
  all day.
- The mount must be **rigid**: a pole or wall that doesn't sway or turn in the
  wind. If the camera moves, the water maps are wrong.
- Keep the unit away from large metal objects if you can; they confuse the compass.

### F. Power on the unit and connect

1. Turn on your phone's hotspot.
2. Connect the unit's battery. Keep the box open. The unit switches itself on
   after about 10 seconds.
3. Connect your laptop to the **same hotspot**.
4. Wait 2 minutes, then in the terminal type:

   ```
   ssh pi@ufo-01-01-NNN
   ```

   **If it doesn't connect** after 5 minutes, look at the small white light on
   the **Witty Pi board** (the board on top of the Raspberry Pi, with a small
   push button):
   - **It blinks briefly every few seconds:** the unit is off. Press the button
     once, wait 2 minutes and try again.
   - **Anything else:** the unit is on. **Don't press the button**: on a running
     unit it means "switch off". Check that the laptop is on the hotspot and
     signed in to Tailscale, then call the team.

### G. Start the setup program

At the unit's command line (the line ending in `$`), copy and paste this, then
press Enter:

```
cd ~/SU-WaterCam && venv/bin/python tools/field_setup.py
```

Do this **first, before anything else**: its first step keeps the unit switched
on while you work. Without it, the unit can switch itself off in the middle of
setup.

**How the program talks to you:**

- Each step starts with `Step N of 12` and a title, then tells you what it is
  doing or what to do.
- Questions that need yes or no: type `y` or `n` and press Enter. Just pressing
  Enter picks the answer shown in capitals (for example `[Y/n]` means yes).
- When it says "Press Enter when...", do the thing first, then press Enter.
- Each step ends with one of these:

  | You see | It means | What to do |
  |---|---|---|
  | `[ OK ]` | Passed | Nothing; it moves on by itself. |
  | `[SKIP]` | Not needed here | Nothing. |
  | `[WARN]` | Works, but not ideal | Read the message. It asks `r = repeat, c = carry on, s = skip, q = stop`. Pressing Enter carries on. |
  | `[FAIL]` | Must be fixed | Read the message, fix what it says, then press Enter to repeat the step. If you can't fix it, call the team. |

- **If the connection drops** (laptop sleeps, hotspot hiccups), the finished
  steps are kept; the step that was running starts again. Reconnect (section F, item 4) and paste the same command again. It shows
  "AN UNFINISHED SETUP IS SAVED" with the steps already done, and asks
  "Continue it?": press Enter (yes), and it carries on from where it stopped.
  If you answer `n`, it asks whether to keep the finished steps in the new
  setup: answer `y` unless the team told you to start over.
- To stop on purpose, type `q`.
- To skip a step (for example the compass calibration when the unit is already
  fixed in place), type `s` at any of its questions, or at the
  `r / c / s / q` question after it. A skipped step isn't offered again when you
  continue later; `c` after a `[FAIL]` keeps the failure, and the step is offered
  again next time. Steps 0 (start), 5 (mount) and 11 (finish) can't be skipped.

Now follow the steps below. They match the program's step numbers.

### Step 0: Start

It shows the unit's name, its software version and its clock. Check that the
name matches the unit sheet.

- **"Is that your setup hotspot (your phone), not the site's own Wi-Fi?"**: type
  `y` (it is your phone).
- **"Set it from network time now?"** (only if the clock is off): type `y`.

### Step 1: Check the node

It checks the battery, radios, GPS, compass and camera. This can take up to 2
minutes. Just wait.

If it fails with "under-voltage" or a power problem: check that the battery is
charged and its cable is pushed in firmly, then repeat.

A `[WARN]` that says only the GPS has no position yet is normal, especially
indoors or right after the unit was switched on: press Enter to carry on. The GPS
gets its position outdoors within a few minutes, and the first capture (Step 10)
waits for it.

### Step 2: New site or new angle

**"Is this a new site, or is the camera being re-aimed?"**: type `y` for a new
installation. The unit then forgets where it was before (its old position and
water level are kept in a backup).

### Step 3: Compass calibration (before tightening)

Do this **before the unit is fixed in place**: once it is tightened on the
pole, the metal nearby spoils the compass and you can't turn the box. The
program first asks "Is the unit still loose?". If it is already fixed, answer
`n`: the step is skipped, the unit keeps its earlier compass calibration, and
you tell the team so it is redone at the next visit. If the compass can't
reach 3 within 3 minutes, the calibration stops by itself and says so.

1. With the lid on (not yet sealed), carry the box **at least 10 meters (30 feet) away** from cars, the
   pole, fences and cables.
2. When the program starts, move the box slowly in a **figure-eight** in the air,
   turning it over as you go.
3. Watch for `mag=3` on the screen. Keep going for another 30 seconds after you
   see it.
4. It then checks the result for about a minute: hold the box still, then turn
   it slowly when it asks.

Good: `[ OK ]`, or a result of `3/3/3/3` (a 2 for "accel" is also fine). If the
compass number is below 3, choose `r` and repeat the figure-eight somewhere
farther from metal.

If it fails with "This unit's IMU has never been calibrated", the indoor
calibration from Part 0 wasn't done. Call the team; you can't fix this on site.

### Step 4: Signal at the chosen spot

Hold the unit where it will be mounted, at about the same height, then press
Enter. It checks the LoRa radio and any site Wi-Fi.

- A unit that uses **cellular only** (see the unit sheet) shows a `[WARN]` here
  ("Neither LoRa nor a known Wi-Fi network is good here"). That is expected:
  press Enter to carry on.
- A unit that should use **LoRa**: if LoRa is "not healthy", try a higher or
  more open spot before you mount it.

---

## Part 3: Mounting and at the final position

### Step 5: Mount and record

1. Mount the unit firmly and aim the camera at the area to watch.
   **How to aim it:**
   - Point it **down at the area, as steeply as you can while still covering
     the whole area.** Water seen
     at a shallow angle reflects the sky like a mirror, and the unit then has a
     harder time telling water from ground.
   - Keep the sky out of the picture. A thin strip at the top is fine if you
     need it to cover the area.
   - If you can choose, don't face the camera toward the midday sun (south):
     sunlight reflected off water washes out the photo.

   **Don't seal the case yet.** Press Enter when it is fixed in place.
2. Answer the questions:
   - **Mount height**: the height of the camera above the **water**, in meters
     (for example `2.5`). If you can only measure to the ground, type that
     height, and write on the unit sheet that it is to the ground and roughly
     how far below the ground the water is.
   - **Compass heading**: the direction the camera faces. Metal (the pole, the
     battery) throws a phone compass far off, so don't hold the phone on the
     case: stand 3 to 5 meters behind the unit, away from the pole, hold the
     phone flat (screen up), point its top edge the same way as the camera,
     and type the number of degrees. Only
     press Enter to skip if you really can't take it.
   - **What is it mounted on**: for example `wood post` or `metal pole`.
   - **Any metal or cables close by**: describe them, or press Enter for none.
   - **"Do you have an RTK position for the camera?"**: `n`, unless the team
     asked you to survey the site and you have the RTK readings.
3. **Write on the unit sheet** the mount height and whether it is to the water
   or the ground, the compass heading, and **the angle the camera points
   down**: in the angle app, hold the phone on its edge with its long side
   pointing the same way as the camera, against a side of the case that runs
   that way, and read how many degrees it points below level. Held across
   that direction, or on a side that doesn't run the same way as the camera,
   it gives the wrong angle.

   **Why these numbers matter:** the dashboard turns each photo's water into a
   flood map by working out where every pixel lands on the ground. That needs
   the camera's height, the direction it faces and how far it tilts down. A few
   degrees or half a meter wrong moves water on the map by meters, and the
   unit's own compass is often thrown off by a metal pole. Your readings are
   what the team checks the numbers against.

   **If the team asked you to survey the site** with the RTK receiver (viDoc):
   follow the survey steps in the Georeferencing repository's
   `docs/SCAN_SITE_SURVEY.md`, section 1 (the team can print them for you). In short, after the unit is in its final position:
   - make sure the receiver shows an **RTK fix** before you record any point;
     a point taken without one can be 17 to 19 meters off and is no use;
   - scan **the unit itself and its pole or tree**, from the ground up to the
     unit, from two or three sides, pointing the phone up at it;
   - scan **as much of what the camera sees as you can reach**: the near bank,
     railings, posts and the water's edge. The scan only sees about 4 meters,
     so the far side only counts if you walk over to it;
   - walk past the unit facing the way the camera looks, phone held up
     (watch your footing near the bank: you are looking at the phone, not
     the ground);
   - record a point at the foot of the pole or tree, and one at the water's edge.

### Step 6: Connectivity from the final position

This step tests each way the unit can send data. It takes a few minutes.

- **"Rejoin the LoRa network now?"**: `y` for a LoRa unit (it can take up to 4
  minutes). For a **cellular-only** unit, type `n`.
- **Site Wi-Fi** (only if the unit has one saved): **"Start the test?"**: `y`.
  To test it, the unit leaves your hotspot for up to 6 minutes, so **your
  connection will drop**. Wait 5 minutes, reconnect (section F, item 4), and
  paste the setup command again. It comes back to this step: answer `n` to
  "Rejoin the LoRa network now?" (it already did that) and press Enter at "Test
  the site Wi-Fi again?". It then shows the Wi-Fi result and carries on.
- **"Check cellular and its MTU now?"**: `y` for a unit that uses cellular. The
  check turns the unit's Wi-Fi off for up to 20 minutes, so **your connection will
  drop**, and it needs a laptop that may SSH to the unit (a tailnet admin). Before
  answering `y` at "Start the cellular check?", run the `ssh pi@... true` command it
  shows on that laptop and approve the login if asked. Copy the long command it
  prints. About 5 minutes after the connection drops, run that command on the
  laptop, in bash or zsh (the macOS and Linux default; not fish). While the unit is still checking it prints "not ready yet": run it again
  every minute until it prints `ready` and then a line starting `Done`. The unit
  waits up to 5 minutes once it is ready. When the unit's Wi-Fi is back (within 20
  minutes), reconnect and paste the setup command again: it shows the result. If
  the check ended without a result (the unit lost power, say), it says so and
  offers to run it again.

Good: `[ OK ]` with the ways that work, for example "Working: LoRa, cellular".
A cellular-only unit shows `[WARN]` "LoRa is weak here; the unit will mostly use
cellular": that is expected. `[FAIL]` "No way to send data from here works":
check that the antennas are screwed on, then repeat; if it still fails, call the
team.

### Step 7: Power at the mount

Checks that the unit hasn't restarted since setup started (a restart means a loose power connection) and that the voltage
is good. If it fails, a cable was disturbed while mounting: call the team
before touching the wiring. Keep the case open for now; you close it in
section J.

### Step 8: Mount heading (with RTK)

Skipped unless you entered an RTK position in Step 5. Then it asks for the
position of a surveyed point near the middle of the camera's view.

### Step 9: Reference photo

The unit takes one full-size photo, the same way it takes its normal photos
(about 3 seconds for the camera to settle first). The dashboard draws its water
maps on top of this photo, so it must show the view clearly.

It warns you if the photo is nearly black (lens covered, too dark), nearly white
(pointing at the sky or sun) or blurred (fogged window). Fix the cause, then
type `r` to take it again (pressing Enter carries on). If it still says "nearly
white" even though the view is fine, carry on and tell the team: in that case
**no photo reaches the dashboard**, and the team can use a photo from the first
capture instead. A good photo is sent to the dashboard automatically;
you can look at it there on the unit's page under "Water Projection on Reference
Photo".

### Step 10: First capture and flood baseline

The unit runs one normal capture: photos, water detection, and sending. This
usually takes 2 to 4 minutes, and up to 10 minutes the first time outdoors while
the GPS finds its position. Wait for it.

Then: **"Is the water at its normal level right now (no flooding, no unusual
rain)?"**

- Normal conditions: type `y`. The unit uses this capture as "normal".
- After heavy rain or with high water: type `n`, then type the usual percentage
  of the view that is water if the team gave you one, or press Enter and tell the
  team so they can set it later.

On the dashboard, the unit's page should now show a new reading with a water
mask. (Refresh the page.) **Look at it before you close the case:**
- The water area should cover the water. A mask along the edges of the picture,
  or scattered specks, means a poor water model or a bad view: call the team.
- If the screen says **"WARNING: The segmentation model is the old 5-band one"**,
  its water masks are not usable. Don't leave the unit: call the team.
- Nothing close to the camera should cross the view: a branch, leaves or grass
  near the lens sway in the wind and spoil the readings. Trim it or aim the
  camera slightly away, then repeat steps 9 and 10.

### Step 11: Finish: back on the schedule

1. **Set the wake schedule first.** On the dashboard, open the unit's page and
   find **Wake Schedule**. Choose the schedule named on the unit sheet and save
   it. If you don't have a dashboard account that can change settings, phone the
   team and ask them to do it now.
2. Back in the program: **"Have you saved a schedule on the dashboard just
   now?"**: `y`. The unit picks up the schedule.
   If you could not save one, answer `n`. A unit that was shipped switched off
   for storage keeps its own schedule set aside. The program then asks
   **"Restore the parked schedule (schedule.wpi.deploy)?"**: `y`. Tell the team
   afterward so they can check it on the dashboard.
   If the screen says **"WARNING: this unit will have NO wake schedule"**, the
   unit will not wake by itself. Call the team before you leave.
3. It then turns on **recovery boot** (the unit restarts by itself after its
   battery has run flat and recharged) and checks the **Witty Pi's settings**
   (that it switches the unit back on when power returns), correcting any that
   are wrong. You don't need to do anything; it shows `done:` for each change.
4. **"Stop it connecting to '...' automatically?"** (your hotspot): `y`.
   If it says `not done (needs privileges)`, it shows the command to run. Run
   it as shown, or tell the team.

Good: `[ OK ] The unit is back on its schedule.` The program then shows a
summary of all the steps. A `[FAIL]` that says "Not ready" lists what is still
wrong (for example "still held awake", "wittypi-recovery" or "Witty Pi Default
ON"): choose `r` once; if it fails again, call the team. Don't leave a unit
whose finish step failed: it may not come back on after a cloudy week.

After this step the unit **stays on for about 20 to 30 minutes** for your last
checks (sections H and I), then switches itself off and wakes on its schedule. Go
straight on to section H. If it has already switched off (the Witty Pi's white
light blinks every few seconds), skip H and go to section I, step 2.

---

## Part 4: Before you leave

### H. Run the readiness report

Still logged in to the unit, paste the line for this unit's transport (from the
unit sheet) and press Enter.

- LoRa unit:

  ```
  cd ~/SU-WaterCam && sudo venv/bin/python tools/readiness_check.py --stage deployed
  ```

- Cellular-only unit:

  ```
  cd ~/SU-WaterCam && sudo venv/bin/python tools/readiness_check.py --stage deployed --transport cellular
  ```

- Unit that sends over the site's Wi-Fi:

  ```
  cd ~/SU-WaterCam && sudo venv/bin/python tools/readiness_check.py --stage deployed --transport wifi
  ```

Each line says PASS, WARN or FAIL. **There must be no FAIL.** Among other
things it checks that recovery boot is on and the Witty Pi settings are right. Take a photo of the
screen (or copy the text) for the team. If there is a FAIL, read what it says to
do, and call the team if it isn't clear.

### I. Prove the unit can send data by itself

So far the unit has been talking over your phone's hotspot. This step checks
that it can send a reading with the hotspot gone, the way it will every day.
Every earlier step can pass while this one fails, so don't skip it.

1. Turn the unit off. Paste this and press Enter:

   ```
   sudo poweroff
   ```

   Your connection closes. Wait until the white light on the Witty Pi board
   blinks briefly every few seconds: the unit is now off.
2. **Turn off your phone's hotspot** (keep the phone's mobile data on, so you can
   use the dashboard).
3. Press the **button on the Witty Pi board** once. The unit starts, takes its
   photos, sends them, and switches itself off. This takes about 2 to 5 minutes.
4. On the dashboard, refresh the unit's page every few minutes. A **new
   reading**, timed after you pressed the button, usually appears within 10
   minutes.

If there is no new reading 15 minutes after the button press, don't leave yet:
call the team. They can
tell from the server whether the unit tried to send.

### J. Close up

1. Close the case and seal every cable entry.
2. Check that the solar panel and its cable are secure.
3. Note the time, and tell the team the unit is installed. The team watches the
   first two or three scheduled wakes on the dashboard the same day, while you
   can still return to fix a problem, and again the next morning.

---

## If something goes wrong

| Problem | What to try |
|---|---|
| `ssh` says "Could not resolve hostname" or times out | Check the laptop and the unit are on the same hotspot and Tailscale is signed in on the laptop. If the Witty Pi's white light blinks every few seconds (unit off), press its button once, wait 2 minutes, try again. Otherwise don't press it; call the team. |
| The unit switched off in the middle of setup (the white light blinks every few seconds) | Press the Witty Pi button once, wait 2 minutes, reconnect and run the setup command again. It continues where it stopped. |
| Finish fails on a "Witty Pi" setting | The board didn't accept the change. Choose `r` once; if it still fails, call the team. Don't touch the wiring. |
| A step keeps failing | Choose `c` to carry on only if the message says it's safe (a `[WARN]`). For a `[FAIL]`, call the team with the exact message. |
| You need to stop and come back another day | Type `q`. If it asks "Put it back on its normal schedule now?", answer `n`. Then type `sudo poweroff` and press Enter, so the unit doesn't drain its battery while it waits. Next time, press the Witty Pi button once its light blinks every few seconds, reconnect, and run the setup command again: it continues where it stopped. |
| The program asks something not covered here | Press Enter to take the suggested answer only if you understand it; otherwise call the team. |

Everything the program did is saved on the unit (in `~/field_setup/`), so the
team can see afterwards exactly what happened.

---

## Unit sheet (filled in by the team)

Print one per unit. Keep completed sheets private: they hold the site and the
hotspot password.

| Item | Value |
|---|---|
| Unit label and name | UFO-______ / `ufo-01-01-______` |
| Site (name, address) | |
| How it sends data | LoRa / LoRa + cellular / cellular only / site Wi-Fi |
| Setup hotspot name and password (keep private) | |
| Site Wi-Fi saved on the unit | none / name: |
| Wake schedule to choose on the dashboard | |
| Dashboard address | |
| Team phone number during the install | |
| Sunset on install day / latest start time (2 h before) | |
| Part 0 checklist confirmed by (name, date) | |
| RTK survey wanted? | yes / no |

**Filled in on site:** mount height ____ m (to water / ground), phone compass heading ____°,
camera angle down ____°,
mounted on __________, readiness report FAIL-free (yes/no), new reading seen
after the button press at ____:____, sealed and left at ____:____.
