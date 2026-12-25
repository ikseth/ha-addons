"""ha4linux 0.6.1: datos de inventario (sensor hardware y detalle de red), sin Home Assistant ni root."""
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ha4linux"))
from app.sensors import hardware as hw  # noqa: E402
from app.sensors.hardware import HardwareSensor, cpu_model, parse_lsblk  # noqa: E402
from app.sensors.network import NetworkSensor, parse_ip_addresses  # noqa: E402

PROC_NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:     100       1    0    0    0     0          0         0      100       1    0    0    0     0       0          0
  eth0:    2048      10    0    0    0     0          0         0     4096      20    0    0    0     0       0          0
 vlan50:    1024       5    0    0    0     0          0         0     1024       5    0    0    0     0       0          0
veth1a2b:     10       1    0    0    0     0          0         0       10       1    0    0    0     0       0          0
"""

IP_JSON = json.dumps([
    {"ifname": "lo", "link_type": "loopback", "address": "00:00:00:00:00:00", "operstate": "UNKNOWN",
     "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8, "scope": "host"}]},
    {"ifname": "eth0", "link_type": "ether", "address": "52:54:00:aa:bb:cc", "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.0.0.7", "prefixlen": 24, "scope": "global"},
                   {"family": "inet6", "local": "fe80::1", "prefixlen": 64, "scope": "link"}]},
    {"ifname": "vlan50", "link_type": "ether", "address": "52:54:00:aa:bb:cc", "operstate": "LOWERLAYERDOWN",
     "addr_info": []},
    {"ifname": "veth1a2b", "link_type": "ether", "address": "aa:aa:aa:aa:aa:aa", "operstate": "UP", "addr_info": []},
])

LSBLK_JSON = json.dumps({"blockdevices": [
    {"name": "sda", "size": 4000787030016, "model": "WDC WD40EFRX", "serial": "SERIAL-0002", "rota": True, "tran": "sata",
     "type": "disk"},
    {"name": "nvme0n1", "size": "512110190592", "model": "INTEL SSD", "serial": "SERIAL-0001", "rota": "0", "tran": "nvme",
     "type": "disk"},
    {"name": "md127", "size": 1, "model": None, "serial": None, "rota": False, "tran": None, "type": "raid1"},
    {"name": "loop0", "size": 1, "model": None, "serial": None, "rota": False, "tran": None, "type": "loop"},
    {"name": "zram0", "size": 1, "model": None, "serial": None, "rota": False, "tran": None, "type": "disk"},
    {"name": "sr0", "size": 1, "model": "DVD", "serial": None, "rota": True, "tran": "sata", "type": "rom"},
]})


@pytest.fixture
def proc_net_dev(tmp_path):
    p = tmp_path / "net_dev"
    p.write_text(PROC_NET_DEV)
    return str(p)


def _network(proc_net_dev, tmp_path, reader, **kwargs):
    return NetworkSensor(address_reader=reader, sys_class_net=str(tmp_path / "sys"), proc_net_dev=proc_net_dev, **kwargs)


def test_red_anade_mac_estado_y_direcciones_sin_tocar_los_contadores(proc_net_dev, tmp_path):
    data = _network(proc_net_dev, tmp_path, lambda: parse_ip_addresses(IP_JSON)).collect()
    eth0 = data["interfaces"]["eth0"]
    assert eth0["rx_bytes"] == 2048 and eth0["tx_bytes"] == 4096 and "rx_kib_window" in eth0       # como en 0.6.0
    assert eth0["mac"] == "52:54:00:aa:bb:cc" and eth0["state"] == "up"
    assert eth0["addresses"] == [{"family": "inet", "address": "10.0.0.7", "prefix": 24, "scope": "global"},
                                 {"family": "inet6", "address": "fe80::1", "prefix": 64, "scope": "link"}]
    assert data["interfaces"]["vlan50"]["addresses"] == [] and data["interfaces"]["vlan50"]["state"] == "lowerlayerdown"
    assert "lo" not in data["interfaces"] and data["total_rx_bytes"] == 2048 + 1024 + 10


def test_red_respeta_exclude_interfaces(proc_net_dev, tmp_path):
    data = _network(proc_net_dev, tmp_path, lambda: parse_ip_addresses(IP_JSON), exclude_interfaces=["veth*"]).collect()
    assert sorted(data["interfaces"]) == ["eth0", "vlan50"]


def test_red_sin_ip_toma_mac_y_estado_de_sysfs_y_no_inventa_direcciones(proc_net_dev, tmp_path):
    eth0 = tmp_path / "sys" / "eth0"
    eth0.mkdir(parents=True)
    (eth0 / "address").write_text("52:54:00:aa:bb:cc\n")
    (eth0 / "operstate").write_text("up\n")

    def falla():
        raise FileNotFoundError("ip")

    data = _network(proc_net_dev, tmp_path, falla).collect()
    assert data["interfaces"]["eth0"]["mac"] == "52:54:00:aa:bb:cc" and data["interfaces"]["eth0"]["state"] == "up"
    assert "addresses" not in data["interfaces"]["eth0"]          # «el agente no las da», no «ninguna»
    assert data["interfaces"]["vlan50"]["mac"] is None and data["interfaces"]["eth0"]["rx_bytes"] == 2048


def test_red_salida_de_ip_rara_no_tumba_el_sensor(proc_net_dev, tmp_path):
    data = _network(proc_net_dev, tmp_path, lambda: parse_ip_addresses("no es json")).collect()
    assert data["interfaces"]["eth0"]["rx_bytes"] == 2048 and "addresses" not in data["interfaces"]["eth0"]


def test_lsblk_solo_discos_fisicos():
    disks = parse_lsblk(LSBLK_JSON)
    assert [d["name"] for d in disks] == ["nvme0n1", "sda"]
    assert disks[0] == {"name": "nvme0n1", "size_bytes": 512110190592, "model": "INTEL SSD", "serial": "SERIAL-0001",
                        "rotational": False, "transport": "nvme", "type": "disk"}
    assert disks[1]["rotational"] is True and disks[1]["size_bytes"] == 4000787030016


def test_read_disks_usa_lsblk_sin_privilegios():
    with patch("app.sensors.hardware.subprocess.run", return_value=CompletedProcess([], 0, LSBLK_JSON, "")) as run:
        assert len(hw.read_disks()) == 2
    args = run.call_args.args[0]
    assert args[0] == "lsblk" and "--nodeps" in args and "sudo" not in args
    with patch("app.sensors.hardware.subprocess.run", return_value=CompletedProcess([], 32, "", "lsblk: fallo")):
        with pytest.raises(RuntimeError, match="fallo"):
            hw.read_disks()


@pytest.mark.parametrize("cpuinfo,modelo", [
    ("processor\t: 0\nvendor_id\t: AuthenticAMD\nmodel\t\t: 1\nmodel name\t: AMD EPYC 7402P 24-Core Processor\n",
     "AMD EPYC 7402P 24-Core Processor"),
    ("processor\t: 0\nBogoMIPS\t: 108.00\nCPU part\t: 0xd08\n\nHardware\t: BCM2835\nModel\t\t: Raspberry Pi 4 Model B Rev 1.4\n",
     "Raspberry Pi 4 Model B Rev 1.4"),
    ("processor\t: 0\n", None),
    ("", None),
])
def test_modelo_de_cpu(cpuinfo, modelo):
    assert cpu_model(cpuinfo) == modelo


def _maquina(tmp_path, dmi=None, device_tree=None):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "cpuinfo").write_text("model name\t: Intel(R) Xeon(R) CPU E5-2620 v4 @ 2.10GHz\n")
    (proc / "stat").write_text("cpu  1 2 3\nbtime 1766620800\nprocesses 10\n")
    if device_tree:
        (proc / "device-tree").mkdir()
        (proc / "device-tree" / "model").write_text(device_tree + "\x00")
    d = tmp_path / "dmi"
    d.mkdir()
    for name, value in (dmi or {}).items():
        (d / name).write_text(value + "\n")
    return str(proc), str(d)


def test_hardware_completo_sin_numeros_de_serie_de_dmi(tmp_path):
    proc, dmi = _maquina(tmp_path, {"sys_vendor": "ExampleVendor", "product_name": "Example Server 1", "board_vendor": "ExampleVendor",
                                    "board_name": "Example Board", "bios_vendor": "American Megatrends Inc.",
                                    "bios_version": "R13", "bios_date": "05/26/2021",
                                    "product_serial": "NO-DEBE-SALIR"})
    data = HardwareSensor(proc_dir=proc, dmi_dir=dmi, disk_reader=lambda: parse_lsblk(LSBLK_JSON)).collect()
    assert data["cpu_model"] == "Intel(R) Xeon(R) CPU E5-2620 v4 @ 2.10GHz" and data["cpu_count"] >= 1
    assert (data["vendor"], data["product"], data["board"], data["bios_version"]) == ("ExampleVendor", "Example Server 1",
                                                                                   "Example Board", "R13")
    assert data["boot_time"] == "2025-12-25T00:00:00+00:00"
    assert [d["name"] for d in data["disks"]] == ["nvme0n1", "sda"] and data["disks_error"] is None
    assert "NO-DEBE-SALIR" not in json.dumps(data)


def test_hardware_sin_dmi_y_con_relleno_de_fabricante(tmp_path):
    proc, dmi = _maquina(tmp_path, {"sys_vendor": "To be filled by O.E.M.", "product_name": "Default string"},
                         device_tree="Raspberry Pi 4 Model B Rev 1.4")
    data = HardwareSensor(proc_dir=proc, dmi_dir=dmi, disk_reader=lambda: []).collect()
    assert data["vendor"] is None and data["product"] == "Raspberry Pi 4 Model B Rev 1.4" and data["disks"] == []


def test_hardware_sin_lsblk_lo_dice_y_sigue(tmp_path):
    proc, dmi = _maquina(tmp_path)

    def falla():
        raise FileNotFoundError("lsblk")

    data = HardwareSensor(proc_dir=proc, dmi_dir=dmi, disk_reader=falla).collect()
    assert data["disks"] is None and "lsblk" in data["disks_error"] and data["cpu_model"]


def test_hardware_cachea_lo_estatico_pero_no_el_arranque(tmp_path):
    proc, dmi = _maquina(tmp_path)
    lecturas, reloj = [], [0.0]
    sensor = HardwareSensor(proc_dir=proc, dmi_dir=dmi, disk_reader=lambda: lecturas.append(1) or [],
                            cache_ttl_sec=300, clock=lambda: reloj[0])
    sensor.collect()
    reloj[0] = 299
    (Path(proc) / "stat").write_text("btime 1766707200\n")
    assert sensor.collect()["boot_time"] == "2025-12-26T00:00:00+00:00" and len(lecturas) == 1
    reloj[0] = 300
    sensor.collect()
    assert len(lecturas) == 2


def test_el_registro_lo_activa_por_defecto_y_se_puede_apagar(monkeypatch, tmp_path):
    from app.core.config import Settings
    monkeypatch.setenv("HA4LINUX_CONFIG_FILE", str(tmp_path / "no-existe.json"))
    monkeypatch.delenv("HA4LINUX_SENSORS_HARDWARE", raising=False)
    assert Settings().sensors_hardware is True
    monkeypatch.setenv("HA4LINUX_SENSORS_HARDWARE", "false")
    assert Settings().sensors_hardware is False
