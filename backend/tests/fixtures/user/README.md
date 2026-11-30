# User gesture photos

Your own photos, checked by `tests/test_user_samples.py` (skipped while this folder
has none). Capture them from the `Lockmaxxing` folder with:

```powershell
python tools\capture_samples.py
```

Naming: `<Gesture>_<n>.jpg`, where `<Gesture>` is exactly one of
`Closed_Fist`, `Open_Palm`, `Pointing_Up`, `Thumb_Down`, `Thumb_Up`, `Victory`, `ILoveYou`,
or `NoHand_<n>.jpg` for a shot with no hand (expected result `None`).

Tip: fill a good part of the frame with your hand. Small or distant hands are often
not detected.
