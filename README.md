# pipewire-silence-gate

Releases multipoint Bluetooth headphones when a browser or app holds a silent audio stream open on Linux.

Some apps keep an audio stream running after you pause playback and send silence or quiet dither. That keeps the Bluetooth output `RUNNING`, so multipoint headphones assume the computer is still playing and will not switch to your phone. See [brave/brave-browser#57964](https://github.com/brave/brave-browser/issues/57964) for an example.

## Check if this applies to you

Pause all audio, wait about 10 seconds, and run:

```sh
pactl list sinks short | grep bluez
```

If the output still shows `RUNNING`, a silent stream is probably holding the link open. If it shows `SUSPENDED`, this tool will not help.

## How it works

The daemon watches each audio stream feeding your headphones. After 3 seconds of silence, where every sample of an 8 kHz, 16-bit copy stays within +/-8, it moves only that stream to a temporary null sink so the Bluetooth output can suspend. The first audible sample moves the stream back.

It never connects, disconnects, or pairs Bluetooth devices. When the headphones are disconnected, it sleeps and waits for PipeWire events. Stopping the service puts any moved streams back.

Measured once against a simulated Bluetooth output, a silent stream moved about 3.5 seconds after audio stopped, the output suspended about 2 seconds later, and the stream returned within about a quarter of a second once sound resumed.

## Limits and privacy

The very start of a sound can be cut off when a stream comes back.

The daemon reads audio levels in memory with `pw-record` and stores or sends nothing. Each meter sets its application id to `org.gnome.VolumeControl` so GNOME does not show its microphone indicator.

The original version of this script is used daily with one pair of headphones, Bose Noise Cancelling Headphones 700, on Ubuntu 26.04 with PipeWire 1.6.2 and WirePlumber 0.5.13. Other setups are untested.

## Requirements

- Python 3, standard library only
- systemd user services
- PipeWire tools: `pw-dump`, `pw-mon`, `pw-cli`, `pw-record`, `pw-metadata`
- `stdbuf` from coreutils
- WirePlumber 0.5 or later for `51-bluetooth-suspend.conf`

## Install

Clone the repository to `~/.local/share/pipewire-silence-gate`, which is the path `silence-gate@.service` expects, and copy the unit and WirePlumber config into place:

```sh
git clone https://github.com/pussinaink-prog/pipewire-silence-gate.git ~/.local/share/pipewire-silence-gate
mkdir -p ~/.config/systemd/user ~/.config/wireplumber/wireplumber.conf.d
cp ~/.local/share/pipewire-silence-gate/silence-gate@.service ~/.config/systemd/user/
cp ~/.local/share/pipewire-silence-gate/51-bluetooth-suspend.conf ~/.config/wireplumber/wireplumber.conf.d/
systemctl --user restart wireplumber.service
```

`51-bluetooth-suspend.conf` shortens the suspend delay from the default 5 seconds to 2 seconds for all Bluetooth outputs.

Find your headphones' address with `bluetoothctl devices`, then reload systemd and enable the service with your address in uppercase:

```sh
systemctl --user daemon-reload
systemctl --user enable --now silence-gate@AA:BB:CC:DD:EE:FF.service
```

## Logs, tests, and uninstall

View logs with `journalctl --user -u 'silence-gate@*'`. Run the unit tests from the cloned directory with `python3 -m unittest`.

To uninstall, disable and stop the service, remove `~/.local/share/pipewire-silence-gate` and the two copied files, then run `systemctl --user daemon-reload` and `systemctl --user restart wireplumber.service`.

## Related

[diegoZN1/pipewire-bluetooth-multipoint](https://github.com/diegoZN1/pipewire-bluetooth-multipoint) addresses other causes of stuck multipoint switching, including suspend delay, `mpris-proxy`, and headset profile autoswitch. Both projects configure the Bluetooth suspend delay, so install only one of the two WirePlumber config files.

## License

MIT.
