# Amcrest PTZ Bridge - *VibeCoded*

Amcrest PTZ Bridge exposes the local Dahua DVRIP pan, tilt, and preset controls of an Amcrest SmartHome camera as a small ONVIF service that Frigate can use. Video and audio continue to flow directly between the camera and Frigate/go2rtc; this container handles movement commands only. I absolutely hate the amcrest smarthome app and want to use it as little as possible so i wanted all ptz controls through frigate so i vibecoded this. It doesnt reach out to the internet, it doesnt send creds anywhere.

The project is designed for one camera per container instance. Install another instance with a different name and host port for each additional camera.

## Data flow

```text
Frigate PTZ controls
        |
        | ONVIF ContinuousMove / Stop / Presets
        v
Amcrest PTZ Bridge :18880
        |
        | local authenticated DVRIP (with keepalive)
        v
Amcrest camera :37777
```

Every movement has a configurable fail-safe timer, so the bridge stops the camera even if the ONVIF client loses its connection before sending `Stop`.

## Amcrest ASH21 notes

- **Camera password:** Use the local camera password set during initial camera setup (not your Amcrest SmartHome cloud/app account password). If you changed it in the app, some ASH21 firmware revisions continue using the original setup password for local RTSP/DVRIP access unless factory-reset.
- **Disable Smart Tracking:** Turn off on-camera auto-tracking in the Amcrest app so camera-side tracking does not fight ONVIF PTZ moves.
- **Static IP / DHCP reservation:** Assign a DHCP reservation for the camera so `CAMERA_HOST` does not change.
- **Video codec (`H264` vs `H265`):** ASH21-B-V2 typically defaults to `H265` while ASH21-B-V3 often uses `H264` (relevant for WebRTC/ONVIF profile metadata and configurable via `VIDEO_ENCODING` or Amcrest IP Config Tool).
- **Speed mapping:** If pan or tilt speed behaves unexpectedly on a particular firmware revision, try switching `SPEED_MODE` from `axis` to `standard`.

## Unraid installation

Search for **Amcrest PTZ Bridge** in Unraid Community Applications and install it from the app listing.

Configure:

- a unique ONVIF host port, beginning with `18880`;
- the camera's LAN IP address;
- a local camera username and either a password or the optional secret-file settings;
- optional movement timeout, pan/tilt inversion, ONVIF credentials, and client allowlist settings.

For a second camera, install a second instance and use port `18881`, then `18882`, and so on.

### Password choices

The App Store form includes both supported credential methods; you do not need to use **Add another Path, Port, Variable, Label or Device**.

- **Standard:** enter **Camera password** and leave both advanced secret-file fields blank.
- **Secret file:** create a host file containing only the camera password, leave **Camera password** blank, select that file in **Camera password secret file** (mounted read-only), and set **Camera password file** to `/run/secrets/camera_password`. The host file must be readable by container user `10001`; restrict it to that user where your storage permissions allow.

Both secret-file settings are optional and blank in the published template. The template never contains a camera address, username, password, or a developer-specific host path.

## Connect the bridge to Frigate

The bridge does not replace the camera's existing `ffmpeg` or go2rtc stream configuration. It adds the ONVIF endpoint that Frigate uses for the PTZ buttons.

1. In Frigate, open **Settings > Configuration Editor**. If you edit the file directly, use `config.yml` in the host directory mapped to Frigate's `/config` directory (commonly `/mnt/user/appdata/frigate/config.yml` on Unraid).
2. Find the existing camera under the top-level `cameras:` section.
3. Add `onvif:` inside that camera, at the same indentation level as `ffmpeg:`, `detect:`, `objects:`, and `zones:`. Do not add a second copy of the camera name and do not put `onvif:` inside `ffmpeg:`.
4. Set `host` to the Unraid server's LAN address, not the camera's address. Set `port` to the **ONVIF host port** chosen for this bridge container.

The following example uses the documentation-only address `192.0.2.10`; replace it with your Unraid server address. Keep the camera's existing stream and detection keys unchanged.

```yaml
cameras:
  patio_camera:
    # Existing ffmpeg, detect, objects, zones, and other settings stay here.

    # Add this block to this existing camera definition.
    onvif:
      host: 192.0.2.10  # Replace with the Unraid server LAN address.
      port: 18880       # Match this bridge instance's ONVIF host port.
      user: ""          # Set if ONVIF_USERNAME/ONVIF_PASSWORD are configured.
      password: ""
```

Unless `ONVIF_USERNAME` and `ONVIF_PASSWORD` are set, the bridge does not require ONVIF authentication, though Frigate may still expect explicit empty `user` and `password` values. Validate the configuration, then use **Save & Restart**. Open that camera's Live page after Frigate restarts; the PTZ controls should be available there.

For additional cameras, install one bridge instance per camera and assign each instance a unique host port (`18880`, `18881`, and so on). Add the corresponding `onvif:` block under each Frigate camera. Do not point Frigate at the camera's DVRIP port `37777`; that connection is made privately by the bridge.

If the controls do not appear, open `http://UNRAID_SERVER_IP:ONVIF_HOST_PORT/health` from your LAN and confirm that it reports healthy, then check the Frigate logs for ONVIF connection errors. This bridge implements continuous pan/tilt, stop, and preset commands (`GetPresets`, `GotoPreset`, `SetPreset`, `RemovePreset`) when supported by the camera firmware; it does not add optical zoom or Frigate autotracking support.

For Frigate's complete ONVIF settings, see the [official camera configuration documentation](https://docs.frigate.video/configuration/cameras/#setting-up-camera-ptz-controls).

## Configuration

| Environment variable | Default | Purpose |
|---|---:|---|
| `CAMERA_HOST` | required | Camera LAN IP address or hostname |
| `CAMERA_USERNAME` | `admin` | Local camera account |
| `CAMERA_PASSWORD` | empty | Local camera password; required unless `CAMERA_PASSWORD_FILE` is used |
| `CAMERA_PASSWORD_FILE` | empty | Optional file containing the password; takes precedence over `CAMERA_PASSWORD` |
| `CAMERA_NAME` | `amcrest-camera` | ONVIF device/profile name |
| `CAMERA_MODEL` | `Amcrest SmartHome PTZ` | Model string reported through ONVIF |
| `CAMERA_PORT` | `37777` | Dahua DVRIP port |
| `CAMERA_CHANNEL` | `0` | DVRIP channel |
| `LISTEN_PORT` | `18880` | Internal ONVIF listener port |
| `MAX_MOVE_SECONDS` | `1.25` | Movement fail-safe timeout |
| `RPC_TIMEOUT` | `5.0` | Socket timeout in seconds for DVRIP login and RPC calls |
| `KEEPALIVE_SECONDS` | `25.0` | Idle DVRIP `global.keepAlive` heartbeat interval (`0` disables) |
| `INVERT_PAN` | `false` | Reverse horizontal pan direction |
| `INVERT_TILT` | `false` | Reverse vertical tilt direction |
| `SPEED_MODE` | `axis` | DVRIP speed parameter mapping (`axis` or `standard`) |
| `VIDEO_ENCODING` | `H265` | Codec reported in ONVIF `GetProfiles` (`H264` or `H265`) |
| `ONVIF_USERNAME` | empty | Optional ONVIF authentication username (WS-Security or HTTP Basic) |
| `ONVIF_PASSWORD` | empty | Optional ONVIF authentication password |
| `ONVIF_PASSWORD_FILE` | empty | Optional file containing `ONVIF_PASSWORD`; takes precedence over `ONVIF_PASSWORD` |
| `ALLOWED_CLIENTS` | empty | Optional comma-separated IP/CIDR allowlist |
| `LOG_LEVEL` | `INFO` | Python log level |

When `ALLOWED_CLIENTS` is empty and ONVIF authentication is unset, any client able to reach the published Docker port can issue PTZ commands. Docker NAT can make local clients appear as a `172.16.0.0/12` gateway address, so test an allowlist carefully (or enable `ONVIF_USERNAME`/`ONVIF_PASSWORD` instead). Loopback health checks are always permitted.

### Advanced YAML mode

Set `BRIDGE_CONFIG=/config/config.yml` and mount a YAML file to use the original multi-camera configuration mode (supporting `password_file`, `password`, and `password_env`, plus all per-camera tuning fields shown in `config.example.yml`). The Community Applications template intentionally uses environment variables and one instance per camera because that produces a safer and clearer Unraid installation form.

## Network and internet access

At runtime the application listens for ONVIF requests, connects to the configured camera over local TCP port `37777`, and checks its own localhost health endpoint. It contains no telemetry, advertising, or cloud integration.

Building the image requires internet access to pull the Python base image and install `PyYAML`. Unraid also contacts GHCR to pull images and check for updates. Docker bridge networking technically permits outbound internet access unless the administrator adds an egress firewall rule.

The `www.onvif.org` strings in `bridge.py` are XML namespace identifiers; they are not outbound web requests.

## Local Docker run

```bash
docker run -d \
  --name amcrest-ptz-bridge \
  -p 18880:18880/tcp \
  -e CAMERA_HOST=192.0.2.25 \
  -e CAMERA_USERNAME=admin \
  -e CAMERA_PASSWORD='replace-me' \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=16m \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  ghcr.io/gaming09/amcrest-ptz-bridge:latest
```

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python scripts/validate_repository.py --submission
docker build -t amcrest-ptz-bridge:dev .
```

## Security and credentials

The published app template ships with a blank camera password field and contains no developer camera address, name, username, or credential. Each installer must provide credentials for their own camera.

After installation, Unraid stores a standard password locally in that server's per-container DockerMan template and Docker configuration so the existing container can be edited or recreated. Depending on the Unraid version, an administrator may be able to view that local value on the Edit page or through Docker inspection. It is never uploaded to this repository by the app.

For file-based secret handling, use the built-in advanced **Camera password secret file** and **Camera password file** fields described above. The bridge mounts the file read-only, reads it at runtime, and does not store the real password in a Docker environment variable.

The container runs as an unprivileged user, drops Linux capabilities in the Unraid template, uses a read-only root filesystem, and does not require access to Unraid shares or the Docker socket.

See [SECURITY.md](SECURITY.md) for vulnerability reporting.

## License and attribution

Bridge code is MIT licensed. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

This project is not affiliated with or endorsed by Amcrest, Dahua, Frigate, or Unraid.
