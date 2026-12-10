import pytest

from opus import containers, docker_controller
from opus.config import settings
from opus.containers import OWNER_LABEL


def _engine_spec(name="sabnzbd"):
    spec = docker_controller.SPEC_BY_NAME[name]
    return {
        "Image": spec.image,
        "Env": [
            f"PUID={settings.engine_uid}",
            f"PGID={settings.engine_gid}",
            f"TZ={settings.timezone}",
        ],
        "Labels": {OWNER_LABEL: "engine", f"{OWNER_LABEL}.name": name},
        "HostConfig": {
            "Binds": [
                f"{settings.engines_host_dir}/{name}:{spec.config_mount}",
                f"{settings.landing_host_dir}:/landing",
            ],
            "RestartPolicy": {"Name": "unless-stopped"},
            "Memory": settings.engine_memory_limit_bytes,
            "PidsLimit": settings.engine_pids_limit,
            "LogConfig": containers.LOG_CONFIG,
        },
        "NetworkingConfig": {"EndpointsConfig": {settings.engine_network: {}}},
    }


def test_controller_allows_only_the_catalogued_engine_contract():
    body = _engine_spec()
    assert docker_controller._allowed("POST", "containers/create", {"name": "opus_sabnzbd"}, body)
    assert docker_controller._allowed("POST", "images/create",
                                      {"fromImage": body["Image"]}, None)
    assert docker_controller._allowed("GET", f"images/{body['Image']}/json", {}, None)
    assert docker_controller._allowed("POST", "containers/opus_sabnzbd/start", {}, None)


def test_controller_refuses_host_escape_fields_and_unknown_containers():
    body = _engine_spec()
    body["HostConfig"]["Privileged"] = True
    assert not docker_controller._allowed("POST", "containers/create", {"name": "opus_sabnzbd"}, body)
    assert not docker_controller._allowed("POST", "containers/create", {"name": "arbitrary"}, _engine_spec())
    assert not docker_controller._allowed("DELETE", "containers/opus_library", {}, None)


def test_controller_refuses_a_bundled_engine_without_its_resource_limits():
    body = _engine_spec()
    body["HostConfig"]["Memory"] = settings.engine_memory_limit_bytes + 1
    assert not docker_controller._allowed("POST", "containers/create", {"name": "opus_sabnzbd"}, body)


@pytest.mark.parametrize("log", [None, {"Type": "json-file"},
                                 {"Type": "json-file", "Config": {"max-size": "2g", "max-file": "3"}}])
def test_controller_refuses_an_engine_whose_log_is_not_bounded(log):
    body = _engine_spec()
    if log is None:
        del body["HostConfig"]["LogConfig"]
    else:
        body["HostConfig"]["LogConfig"] = log
    assert not docker_controller._allowed("POST", "containers/create", {"name": "opus_sabnzbd"}, body)


@pytest.mark.parametrize("use_vpn", [False, True])
def test_every_container_opus_defines_bounds_its_log(use_vpn):
    spec = docker_controller.SPEC_BY_NAME["prowlarr"]
    for definition in (containers.engine_spec(spec, {}, use_vpn), containers.vpn_spec(spec, {}),
                       containers.solver_spec(spec, use_vpn)):
        assert definition["HostConfig"]["LogConfig"] == containers.LOG_CONFIG


def test_every_image_is_named_by_its_exact_release():
    for image in docker_controller._IMAGES:
        tag = image.rsplit(":", 1)[-1]
        assert tag != "latest" and tag.count(".") >= 2, image


def test_controller_accepts_only_the_vpn_tunnel_resource_profile():
    spec = docker_controller.SPEC_BY_NAME["qbittorrent"]
    body = containers.vpn_spec(spec, {})
    assert docker_controller._allowed("POST", "containers/create", {"name": "opus_vpn_qbittorrent"}, body)
    body["HostConfig"]["PidsLimit"] = settings.vpn_pids_limit + 1
    assert not docker_controller._allowed("POST", "containers/create", {"name": "opus_vpn_qbittorrent"}, body)


@pytest.mark.parametrize("use_vpn", [False, True])
def test_controller_accepts_the_solver_only_beside_the_engine_that_has_one(use_vpn):
    body = containers.solver_spec(docker_controller.SPEC_BY_NAME["prowlarr"], use_vpn)
    create = ("POST", "containers/create")
    assert docker_controller._allowed(*create, {"name": "opus_solver_prowlarr"}, body)
    assert docker_controller._allowed("POST", "images/create", {"fromImage": body["Image"]}, None)
    assert not docker_controller._allowed(*create, {"name": "opus_solver_sabnzbd"}, body)
    assert not docker_controller._allowed(*create, {"name": "opus_prowlarr"}, body)
    wider = {**body, "HostConfig": {**body["HostConfig"], "Tmpfs": {"/config": "", "/etc": ""}}}
    assert not docker_controller._allowed(*create, {"name": "opus_solver_prowlarr"}, wider)
    body["HostConfig"]["Binds"] = ["/:/host"]
    assert not docker_controller._allowed(*create, {"name": "opus_solver_prowlarr"}, body)


def test_controller_rejects_a_share_bind_that_escapes_media_with_traversal(monkeypatch):
    monkeypatch.setattr(settings, "media_host_dir", "/mnt/media")
    body = _engine_spec("slskd")
    body["HostConfig"]["Binds"].append(f"{settings.media_host_dir}/../../etc:/music:ro")
    assert not docker_controller._allowed("POST", "containers/create", {"name": "opus_slskd"}, body)
    body["HostConfig"]["Binds"][-1] = f"{settings.media_host_dir}/music:/music:ro"
    assert docker_controller._allowed("POST", "containers/create", {"name": "opus_slskd"}, body)


def test_only_the_searchers_tunnel_opens_a_proxy():
    create = ("POST", "containers/create")
    lent = containers.vpn_spec(docker_controller.SPEC_BY_NAME["prowlarr"], {})
    assert "HTTPPROXY=on" in lent["Env"]
    assert docker_controller._allowed(*create, {"name": "opus_vpn_prowlarr"}, lent)
    kept = containers.vpn_spec(docker_controller.SPEC_BY_NAME["qbittorrent"], {})
    widened = {**kept, "Env": [*kept["Env"], "HTTPPROXY=on"]}
    assert not docker_controller._allowed(*create, {"name": "opus_vpn_qbittorrent"}, widened)


def test_every_image_the_controller_lets_through_names_its_tag():
    assert all(containers.tagged(image) for image in docker_controller._IMAGES)


@pytest.mark.parametrize(("image", "tagged"), [
    ("qmcgaw/gluetun", False),
    ("qmcgaw/gluetun:v3", True),
    ("registry.local:5000/gluetun", False),
    ("registry.local:5000/gluetun:v3", True),
    ("qmcgaw/gluetun@sha256:abc", True),
])
def test_an_image_without_a_tag_is_told_apart(image, tagged):
    assert containers.tagged(image) is tagged


async def test_an_untagged_pull_is_refused_before_the_daemon_is_asked():
    with pytest.raises(containers.ContainerError, match="every tag"):
        await containers.Docker(socket_path="/nonexistent").pull("qmcgaw/gluetun")
