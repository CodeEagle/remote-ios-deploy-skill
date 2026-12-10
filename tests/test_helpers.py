import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


bridge = module('bridge')
deploy = module('build_deploy')


def sample_env():
    return dict(PHONE_ADDRESS='127.0.0.2', LOCAL_IP='127.0.0.1',
                RP_HOSTNAME='test-phone.local', RP_INSTANCE='unit-test',
                RP_AUTHTAG='unit-test', RP_VER='26', RP_MINVER='8', RP_FLAGS='0')


class ConfigurationTests(unittest.TestCase):
    def test_port_ranges_and_deduplication(self):
        self.assertEqual(bridge.parse_ports('50001-50003,50002,49152'), [49152, 50001, 50002, 50003])

    def test_invalid_or_oversized_ranges_rejected(self):
        for value in ('0', '65536', '5-1', '1-2-3', '1,', 'x', '1-5000'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bridge.parse_ports(value)

    def test_missing_identity_fails_before_network(self):
        with self.assertRaisesRegex(ValueError, 'PHONE_ADDRESS'):
            bridge.settings({})

    def test_rejects_unconfigured_template_and_wildcard_binding(self):
        for value in ('REPLACE_THIS_MAC_LAN_IPV4', '0.0.0.0'):
            env = sample_env()
            env['LOCAL_IP'] = value
            with self.assertRaises(ValueError):
                bridge.settings(env)

    def test_socat_endpoint_cannot_inject_options(self):
        env = sample_env()
        env['PHONE_ADDRESS'] = '127.0.0.2,exec=bad'
        with self.assertRaises(ValueError):
            bridge.settings(env)

    def test_ipv6_relay_commands(self):
        env = sample_env()
        env.update(PHONE_ADDRESS='2001:db8::1', TUNNEL_PORTS='49941')
        commands = list(bridge.relay_commands(bridge.settings(env), '/usr/bin/socat'))
        self.assertEqual(len(commands), 4)
        self.assertIn('TCP6:[2001:db8::1]:49941,connect-timeout=5', commands[-2])
        self.assertIn('UDP6:[2001:db8::1]:49941', commands[-1])

    def test_tcp_and_udp_listener_conflicts_are_not_ignored(self):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            with socket.socket(socket.AF_INET, kind) as listener:
                listener.bind(('127.0.0.1', 0))
                if kind == socket.SOCK_STREAM:
                    listener.listen(1)
                with self.assertRaises(OSError):
                    bridge.check_listeners('127.0.0.1', [listener.getsockname()[1]])


class DeploymentTests(unittest.TestCase):
    def settings(self, platform='iphoneos', bundle='com.example.Probe', path='/tmp/device-build'):
        return {'buildSettings': dict(PRODUCT_BUNDLE_IDENTIFIER=bundle,
                WRAPPER_EXTENSION='app', PLATFORM_NAME=platform,
                TARGET_BUILD_DIR=path, FULL_PRODUCT_NAME='Probe.app')}

    def test_selects_only_intended_device_product(self):
        rows = [self.settings(platform='iphonesimulator'), self.settings(bundle='com.example.Other'), self.settings()]
        self.assertEqual(deploy.select_app(rows, 'com.example.Probe'), pathlib.Path('/tmp/device-build/Probe.app'))

    def test_ambiguous_product_stops(self):
        with self.assertRaises(ValueError):
            deploy.select_app([self.settings(), self.settings(path='/tmp/other')], 'com.example.Probe')

    def test_launch_response_is_not_runtime_success(self):
        launch = {'info': {'outcome': 'success'}, 'result': {'process': {'processIdentifier': 123, 'executable': 'file:///Probe.app/Probe'}}}
        for processes in ([], [{'processIdentifier': 124, 'executable': 'file:///Probe.app/Probe'}],
                          [{'processIdentifier': 123, 'executable': 'file:///Other.app/Other'}]):
            with self.assertRaises(ValueError):
                deploy.require_same_process(launch, {'result': {'runningProcesses': processes}})
        self.assertEqual(deploy.require_same_process(launch, {'result': {'runningProcesses': [launch['result']['process']]}}), 123)

    def test_failed_build_never_installs_cached_app(self):
        with tempfile.TemporaryDirectory() as temp:
            project = pathlib.Path(temp) / 'Probe.xcodeproj'
            project.mkdir()
            args = ['build_deploy.py', '--project', str(project), '--scheme', 'Probe',
                    '--bundle-id', 'com.example.Probe', '--device', 'unit-test']
            with mock.patch.object(sys, 'argv', args), \
                 mock.patch.object(deploy.tempfile, 'mkdtemp', return_value=temp), \
                 mock.patch.object(deploy.subprocess, 'run', side_effect=subprocess.CalledProcessError(65, 'xcodebuild')) as run:
                self.assertEqual(deploy.main(), 1)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][0], 'xcodebuild')


@unittest.skipUnless(shutil.which('socat'), 'socat not installed; install it for relay integration coverage')
class RelayIntegrationTests(unittest.TestCase):
    def test_tcp_transfer_and_signal_cleanup_without_bonjour(self):
        # No real phone or multicast advertisement: replace only discovery with sleep.
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            server.bind(('::1', 0))
            server.listen(4)
            server.settimeout(8)
            port = server.getsockname()[1]
            env = sample_env()
            env.update(PHONE_ADDRESS='::1', CONTROL_PORT=str(port), TUNNEL_PORTS=str(port))
            data = bridge.settings(env)
            code = '''import sys,subprocess
sys.path.insert(0,sys.argv[1])
import bridge,json
real=bridge.subprocess.Popen
def spawn(command,**kwargs):
    return real(['/bin/sleep','60'] if command[0]=='fake-discovery' else command,**kwargs)
bridge.subprocess.Popen=spawn
bridge.supervise(json.loads(sys.argv[2]),sys.argv[3],'fake-discovery')
'''
            errors = []
            def echo():
                try:
                    with server.accept()[0] as peer:
                        peer.settimeout(5)
                        peer.sendall(peer.recv(64))
                except OSError as error:
                    errors.append(error)
            worker = threading.Thread(target=echo, daemon=True)
            worker.start()
            child = subprocess.Popen([sys.executable, '-c', code, str(ROOT/'scripts'), json.dumps(data), shutil.which('socat')],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                time.sleep(1.5)
                self.assertIsNone(child.poll())
                with socket.create_connection(('127.0.0.1', port), timeout=3) as client:
                    client.sendall(b'bridge-test')
                    client.settimeout(3)
                    self.assertEqual(client.recv(64), b'bridge-test')
                worker.join(timeout=5)
                self.assertFalse(errors)
            finally:
                if child.poll() is None:
                    child.send_signal(signal.SIGTERM)
                child.communicate(timeout=10)
            bridge.check_listeners('127.0.0.1', [port])


if __name__ == '__main__':
    unittest.main()


class TunnelWatchdogTests(unittest.TestCase):
    """Renew once when observed tunnel activity goes quiet, never for pure idle."""

    @staticmethod
    def _load_auto(**overrides):
        env = {**os.environ, 'PHONE': 'fd00:dead:beef::1', 'LOCAL_IP': '127.0.0.1'}
        env.update(overrides)
        with mock.patch.dict(os.environ, env):
            return module('bridge-auto')

    def test_custom_control_port_is_probed_relayed_and_advertised(self):
        auto = self._load_auto(CONTROL_PORT='50645')
        br = auto.Bridge()
        with mock.patch.object(auto.socket, 'create_connection') as connect, \
             mock.patch.object(auto.shutil, 'which', return_value='socat'), \
             mock.patch.object(br, '_clear_orphan_listeners'), \
             mock.patch.object(br, '_spawn') as spawn:
            self.assertTrue(auto.probe_control(50645))
            br.up(auto.CONTROL_PORT)
            br.publish()
        connect.assert_called_once_with((auto.PHONE, 50645), timeout=5)
        self.assertIn('TCP4-LISTEN:50645', spawn.call_args_list[0].args[0][1])
        self.assertIn('UDP4-LISTEN:50645', spawn.call_args_list[1].args[0][1])
        self.assertEqual(spawn.call_args_list[2].args[0][5], '50645')

    def test_discovery_requires_live_bonjour_and_the_paired_udid(self):
        udid = '00000000-0123456789ABCDEF'
        auto = self._load_auto(BONJOUR_SSH_HOST='trusted-mac', DEVICE_UDID=udid)
        instance = '11111111-2222-3333-4444-555555555555'
        unrelated = 'AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE'
        zone = (
            f'{instance}._remotepairing._tcp SRV 0 0 50645 phone.local.\n'
            f'{unrelated}._remotepairing._tcp SRV 0 0 50999 other.local.\n'
        )
        history = (
            f'Resolved bonjour advert {instance} to identity associated with udid {udid}\n'
            f'Resolved bonjour advert {unrelated} to identity associated with udid 00000000-AAAAAAAAAAAAAAAA\n'
        )
        record = (
            f'{instance}._remotepairing._tcp.local. can be reached at phone.local.:50645 (interface 16)\n'
            f' identifier={instance} authTag=example ver=26 minVer=8 flags=0\n'
        )
        with mock.patch.object(auto, '_helper_dns', side_effect=[zone, record]) as dns, \
             mock.patch.object(auto, '_helper_output', return_value=history), \
             mock.patch.object(auto, 'probe_control', return_value=True) as probe:
            endpoint = auto.discover_control()
        self.assertEqual(endpoint, auto.ControlEndpoint(50645, 'phone.local', instance, 'example', '26', '8', '0'))
        probe.assert_called_once_with(50645)
        dns.assert_called_with('-L', instance, '_remotepairing._tcp', 'local.')

        with mock.patch.object(auto, '_helper_dns', return_value=zone), \
             mock.patch.object(auto, '_helper_output', return_value=history), \
             mock.patch.object(auto, 'probe_control', return_value=False) as probe:
            self.assertIsNone(auto.discover_control())
        probe.assert_called_once_with(50645)

        with mock.patch.object(auto, '_helper_dns', side_effect=[zone, record]), \
             mock.patch.object(auto, '_helper_output', return_value=''), \
             mock.patch.object(auto.subprocess, 'check_output', return_value=history) as local_log, \
             mock.patch.object(auto, 'probe_control', return_value=True):
            self.assertEqual(auto.discover_control(), endpoint)
        self.assertEqual(local_log.call_args.args[0][-2:], ['--last', '2h'])

        timeout = subprocess.TimeoutExpired('log show', 12)
        with mock.patch.object(auto, '_helper_dns', side_effect=[zone, record]), \
             mock.patch.object(auto, '_helper_output', side_effect=[timeout, history]) as helper_log, \
             mock.patch.object(auto.subprocess, 'check_output', side_effect=timeout) as local_log, \
             mock.patch.object(auto, 'probe_control', return_value=True):
            self.assertEqual(auto.discover_control(), endpoint)
        local_log.assert_called_once()
        self.assertTrue(helper_log.call_args.args[0].endswith('--last 2h'))

    def test_prefetched_tunnel_extends_the_next_port_window(self):
        auto = self._load_auto(PREFETCH='2')
        br = auto.Bridge()
        listener = mock.Mock()
        listener.poll.return_value = None
        with mock.patch.object(auto.shutil, 'which', return_value='socat'), \
             mock.patch.object(br, '_clear_orphan_listeners'), \
             mock.patch.object(br, '_spawn', return_value=listener) as spawn:
            br.up(52004)
            self.assertEqual(br.prefetched, {52005, 52006})
            self.assertEqual(spawn.call_count, 6)
            br.up(52005)
            self.assertEqual(br.prefetched, {52006, 52007})
            self.assertEqual(spawn.call_count, 8)

    def test_cleanup_keeps_new_prefetch_after_long_idle(self):
        auto = self._load_auto(IDLE_TTL='600')
        br = auto.Bridge()
        br.last_seen = {52005: 995.0, 52006: 100.0}
        br.prefetched = set(br.last_seen)

        async def busy_ports():
            br.stopping = True
            return set()

        with mock.patch.object(auto.time, 'time', return_value=1000.0), \
             mock.patch.object(auto.asyncio, 'sleep', new_callable=mock.AsyncMock), \
             mock.patch.object(br, '_busy_ports', side_effect=busy_ports), \
             mock.patch.object(br, 'down') as down:
            asyncio.run(br.cleanup_loop())
        down.assert_called_once_with(52006)

    def test_renew_advert_sigkills_a_live_publisher(self):
        auto = self._load_auto()
        br = auto.Bridge()
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            br.publisher = proc
            br.renew_advert()
            proc.wait(timeout=10)
            self.assertIsNotNone(proc.returncode)
            self.assertNotEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_renew_advert_ignores_missing_or_dead_publisher(self):
        auto = self._load_auto()
        br = auto.Bridge()
        br.publisher = None
        br.renew_advert()          # must not raise
        dead = subprocess.Popen([sys.executable, '-c', ''],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dead.wait(timeout=5)
        br.publisher = dead
        br.renew_advert()          # already exited: no-op, no exception
        self.assertIsNotNone(dead.returncode)

    @staticmethod
    def _tunnel_event(timestamp, port=49999):
        return json.dumps({
            'timestamp': datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
            'eventMessage': f"Got tunnel endpoint: '127.0.0.1%en1:{port}'",
        })

    def _run_health(self, auto, br, ticks, probe=True, *, poll=False, endpoints=()):
        # Exercise main's real condition without network, subprocesses or signals.
        clock = mock.Mock(return_value=1000.0)
        ticks = iter(ticks)

        async def sleep(delay):
            if delay == auto.HEALTH_INTERVAL:
                tick = next(ticks, None)
                if tick is None:
                    br.stopping = True
                else:
                    clock.return_value = tick

        def publish_advert():
            br.publisher = mock.Mock()
            br.publisher.poll.return_value = None

        if not poll:
            br.poll_due = float('inf')
        with mock.patch.object(auto, 'Bridge', return_value=br), \
             mock.patch.object(auto.shutil, 'which', return_value='/mock/tool'), \
             mock.patch.object(auto, 'probe_control', return_value=probe,
                               side_effect=None if isinstance(probe, bool) else probe), \
             mock.patch.object(auto.time, 'time', clock), \
             mock.patch.object(auto.asyncio, 'sleep', side_effect=sleep), \
             mock.patch.object(br, 'up') as up, \
             mock.patch.object(br, 'reap_dead') as reap, \
             mock.patch.object(br, 'poll_endpoints', side_effect=lambda: list(endpoints)), \
             mock.patch.object(br, 'sweep_tunnel_bands'), \
             mock.patch.object(br, '_terminate'), \
             mock.patch.object(br, 'publish', side_effect=publish_advert) as publish, \
             mock.patch.object(br, 'renew_advert') as renew, \
             mock.patch.object(br, 'watch', new_callable=mock.AsyncMock), \
             mock.patch.object(br, 'cleanup_loop', new_callable=mock.AsyncMock):
            async def run():
                loop = asyncio.get_running_loop()
                with mock.patch.object(loop, 'add_signal_handler'):
                    return await auto.main()
            self.assertEqual(asyncio.run(run()), 0)
        return renew, up, reap, publish

    def test_quiet_watchdog_fires_after_ttl(self):
        auto = self._load_auto()
        auto.TUNNEL_QUIET_TTL = 300.0
        br = auto.Bridge()
        br.had_tunnel = True
        br.last_tunnel_activity = 1000.0
        renew, _, _, _ = self._run_health(auto, br, [1301.0, 1700.0])
        renew.assert_called_once_with()
        self.assertFalse(br.had_tunnel)

    def test_idle_without_tunnel_does_not_renew(self):
        auto = self._load_auto()
        br = auto.Bridge()
        self.assertFalse(br.had_tunnel)
        br.last_tunnel_activity = 0.0
        renew, _, _, _ = self._run_health(auto, br, [1000.0 + auto.TUNNEL_QUIET_TTL])
        renew.assert_not_called()
        self.assertFalse(br.had_tunnel)

    def test_recent_tunnel_does_not_renew(self):
        auto = self._load_auto()
        auto.TUNNEL_QUIET_TTL = 300.0
        br = auto.Bridge()
        br.had_tunnel = True
        br.last_tunnel_activity = 1000.0
        renew, _, _, _ = self._run_health(auto, br, [1100.0, 1300.0])
        renew.assert_not_called()
        self.assertTrue(br.had_tunnel)

    def test_stopping_during_health_sleep_skips_rebuild(self):
        auto = self._load_auto()
        br = auto.Bridge()
        renew, up, reap, publish = self._run_health(auto, br, [])
        # Only startup calls are allowed; the health iteration must do no work.
        up.assert_called_once_with(auto.CONTROL_PORT)
        reap.assert_called_once_with()
        publish.assert_called_once_with()
        renew.assert_not_called()

    def test_tunnel_activity_resets_the_quiet_clock(self):
        auto = self._load_auto()
        br = auto.Bridge()
        br.last_tunnel_activity = 0.0
        br.control_ok = True
        br.control_since = 1000.0
        with mock.patch.object(auto.subprocess, 'run') as run, \
             mock.patch.object(br, 'up') as up:
            run.return_value.stdout = self._tunnel_event(1001.0)
            br.bootstrap_tunnel()
        up.assert_called_once_with(49999)
        self.assertEqual(br.last_tunnel_activity, 1001.0)
        self.assertTrue(br.had_tunnel)
        self.assertTrue(br.ever_tunnel)

    def test_watch_tunnel_activity_rearms_watchdog(self):
        auto = self._load_auto()
        br = auto.Bridge()
        br.last_tunnel_activity = 0.0
        br.control_ok = True
        br.control_since = 1000.0
        br.recovery_renew_due = 1120.0

        async def lines():
            yield self._tunnel_event(999.0, 50640).encode()
            yield self._tunnel_event(1001.0).encode()
            br.stopping = True

        proc = mock.Mock(stdout=lines())
        with mock.patch.object(auto.asyncio, 'create_subprocess_exec',
                               new_callable=mock.AsyncMock, return_value=proc), \
             mock.patch.object(br, 'up') as up:
            asyncio.run(br.watch())
        up.assert_called_once_with(49999)
        self.assertGreater(br.last_tunnel_activity, 0.0)
        self.assertTrue(br.had_tunnel)
        self.assertTrue(br.ever_tunnel)
        self.assertEqual(br.recovery_renew_due, 0.0)

    def test_no_retry_within_renew_window(self):
        auto = self._load_auto()
        auto.TUNNEL_QUIET_TTL = 300.0
        auto.RENEW_RETRY = 600.0
        br = auto.Bridge()
        br.had_tunnel = True
        br.last_tunnel_activity = 1000.0
        renew, _, _, _ = self._run_health(auto, br, [1301.0, 1900.0])
        renew.assert_called_once_with()
        self.assertFalse(br.had_tunnel)

    def test_retries_after_renew_window_without_recovery(self):
        auto = self._load_auto()
        auto.TUNNEL_QUIET_TTL = 300.0
        auto.RENEW_RETRY = 600.0
        br = auto.Bridge()
        br.had_tunnel = True
        br.last_tunnel_activity = 1000.0
        renew, _, _, _ = self._run_health(auto, br, [1301.0, 1902.0, 2503.0])
        self.assertEqual(renew.call_count, 3)
        self.assertFalse(br.had_tunnel)
        self.assertGreater(br.last_renew_time, 0.0)

    def test_tunnel_activity_clears_renew_retry(self):
        auto = self._load_auto()
        br = auto.Bridge()
        br.had_tunnel = False
        br.control_ok = True
        br.last_tunnel_activity = 999.0
        br.last_renew_time = 1000.0
        # A negotiated endpoint both rearms the watchdog and ends any retry
        # cycle, so a device that recovers stops being renewed.
        self.assertFalse(br.note_tunnel_endpoint(1000.0, 49999))
        self.assertTrue(br.note_tunnel_endpoint(1001.0, 49999))
        self.assertTrue(br.had_tunnel)
        self.assertEqual(br.last_renew_time, 0.0)

    def test_idle_renews_once_after_control_up_ttl(self):
        auto = self._load_auto()
        auto.IDLE_RENEW_TTL = 100.0
        br = auto.Bridge()
        # probe_control() is mocked true, so main() sets control_since at the
        # clock's start (1000.0); 101s later the stale branch renews the advert.
        self.assertFalse(br.ever_tunnel)
        renew, _, _, _ = self._run_health(auto, br, [1101.0])
        renew.assert_called_once_with()
        self.assertFalse(br.had_tunnel)
        self.assertGreater(br.last_renew_time, 0.0)

    def test_stale_renew_throttled_by_retry_window(self):
        auto = self._load_auto()
        auto.IDLE_RENEW_TTL = 100.0
        auto.RENEW_RETRY = 600.0
        br = auto.Bridge()
        # Renew at 1101s; 1200s sits inside the retry window (no renew), 1703s
        # is past it so exactly one more renew goes out.
        renew, _, _, _ = self._run_health(auto, br, [1101.0, 1200.0, 1703.0])
        self.assertEqual(renew.call_count, 2)
        self.assertFalse(br.had_tunnel)

    def test_tunnel_activity_disables_stale_renew(self):
        auto = self._load_auto()
        auto.IDLE_RENEW_TTL = 100.0
        br = auto.Bridge()
        br.ever_tunnel = True
        renew, _, _, _ = self._run_health(auto, br, [1101.0, 3000.0])
        renew.assert_not_called()

    def test_control_unreachable_does_not_stale_renew(self):
        auto = self._load_auto()
        auto.IDLE_RENEW_TTL = 100.0
        br = auto.Bridge()
        renew, _, _, publish = self._run_health(auto, br, [2000.0, 3000.0], probe=False)
        renew.assert_not_called()
        publish.assert_not_called()

    def test_health_withdraws_offline_advert_and_republishes_on_recovery(self):
        auto = self._load_auto()
        auto.POLL_INTERVAL = 15.0
        auto.POLL_DOWN_INTERVAL = 60.0
        br = auto.Bridge()
        probe = mock.Mock(side_effect=[True, True, False, False, True])
        ticks = [1010.0, 1020.0, 1030.0, 1080.0, 1090.0, 1140.0, 1150.0]
        renew, _, _, publish = self._run_health(auto, br, ticks, probe=probe, poll=True)
        self.assertEqual(probe.call_count, 5)
        self.assertEqual(publish.call_count, 2)
        self.assertTrue(br.control_ok)
        self.assertEqual(br.control_since, 1150.0)
        renew.assert_not_called()

    def test_bootstrap_retries_without_waiting_for_advert_renewal(self):
        auto = self._load_auto()
        br = auto.Bridge()
        self._run_health(auto, br, [1000.0 + auto.BOOTSTRAP_RETRY])
        self.assertEqual(br.bootstrap_retry, 1000.0 + 2 * auto.BOOTSTRAP_RETRY)

    def test_old_endpoint_does_not_stop_retries_after_phone_recovers(self):
        auto = self._load_auto(RECOVERY_RENEW_DELAY='120')
        br = auto.Bridge()
        br.ever_tunnel = True
        probe = mock.Mock(side_effect=[True, True, False, True] + [True] * 5)
        renew, up, _, publish = self._run_health(
            auto, br, [1010.0, 1030.0, 1090.0, 1110.0, 1200.0, 1210.0, 1820.0],
            probe=probe, poll=True, endpoints=[(990.0, 50640)],
        )
        up.assert_any_call(50640)
        self.assertFalse(br.had_tunnel)
        self.assertEqual(br.bootstrap_retry, 1840.0)
        self.assertEqual(publish.call_count, 2)
        self.assertEqual(renew.call_count, 2)

    def test_startup_uses_current_bonjour_identity_with_a_reachable_saved_port(self):
        auto = self._load_auto(BONJOUR_SSH_HOST='trusted-mac', DEVICE_UDID='00000000-0123456789ABCDEF')
        br = auto.Bridge()
        endpoint = br.control._replace(instance='fresh-instance', auth_tag='fresh-tag')
        probe = mock.Mock(return_value=True)
        with mock.patch.object(auto, 'discover_control', return_value=endpoint) as discover:
            _, up, _, publish = self._run_health(auto, br, [], probe=probe)
        discover.assert_called_once_with()
        probe.assert_not_called()
        up.assert_called_once_with(endpoint.port)
        publish.assert_called_once_with()
        self.assertEqual(br.control, endpoint)

    def test_startup_uses_saved_config_if_discovery_is_unavailable(self):
        auto = self._load_auto(BONJOUR_SSH_HOST='trusted-mac', DEVICE_UDID='00000000-0123456789ABCDEF')
        br = auto.Bridge()
        endpoint = br.control
        probe = mock.Mock(return_value=True)
        with mock.patch.object(auto, 'discover_control', return_value=None):
            _, up, _, publish = self._run_health(auto, br, [], probe=probe)
        probe.assert_called_once_with(endpoint.port)
        up.assert_called_once_with(endpoint.port)
        publish.assert_called_once_with()
        self.assertEqual(br.control, endpoint)

    def test_health_switches_control_and_republishes_when_port_changes(self):
        auto = self._load_auto(CONTROL_PORT='50645')
        br = auto.Bridge()
        br.last_seen = {50645: 1000.0, 52004: 1000.0}
        endpoint = auto.ControlEndpoint(49152, 'phone.local', 'fresh-instance', 'example', '26', '8', '0')
        probe = mock.Mock(side_effect=[True, False, True])
        with mock.patch.object(auto, 'discover_control', return_value=endpoint) as discover, \
             mock.patch.object(br, 'down') as down:
            _, up, _, publish = self._run_health(auto, br, [1010.0, 1040.0], probe=probe, poll=True)
        discover.assert_called_once_with()
        self.assertEqual(probe.call_args_list, [mock.call(50645), mock.call(50645), mock.call(49152)])
        down.assert_has_calls([mock.call(50645), mock.call(52004)])
        up.assert_any_call(49152)
        self.assertEqual(br.control, endpoint)
        self.assertEqual(publish.call_count, 2)

    def test_recovery_refreshes_bonjour_identity_on_the_same_port(self):
        auto = self._load_auto()
        br = auto.Bridge()
        br.last_seen = {auto.CONTROL_PORT: 1000.0}
        endpoint = br.control._replace(instance='fresh-instance', auth_tag='fresh-tag')
        with mock.patch.object(auto, 'discover_control', side_effect=[None, endpoint]), \
             mock.patch.object(br, 'down') as down:
            _, _, _, publish = self._run_health(
                auto, br, [1010.0, 1030.0, 1090.0],
                probe=[True, True, False, True], poll=True,
            )
        down.assert_called_once_with(auto.CONTROL_PORT)
        self.assertEqual(br.control, endpoint)
        self.assertEqual(publish.call_count, 2)

    def test_down_signals_the_relay_process_group(self):
        auto = self._load_auto()
        br = auto.Bridge()
        listener = mock.Mock(pid=1234)
        br.relays[(52004, 'TCP')] = listener
        with mock.patch.object(auto.os, 'killpg') as kill_group, \
             mock.patch.object(br, '_terminate') as terminate:
            br.down(52004)
        kill_group.assert_called_once_with(1234, auto.signal.SIGTERM)
        terminate.assert_called_once_with(listener)
        self.assertEqual(br.relays, {})

    def test_reap_dead_preserves_live_half(self):
        auto = self._load_auto()
        for dead_protocol, live_protocol in [('TCP', 'UDP'), ('UDP', 'TCP')]:
            with self.subTest(dead_protocol=dead_protocol):
                br = auto.Bridge()
                port = auto.CONTROL_PORT
                dead = mock.Mock(returncode=1)
                dead.poll.return_value = 1
                live = mock.Mock()
                live.poll.return_value = None
                replacement = mock.Mock()
                br.relays = {(port, dead_protocol): dead, (port, live_protocol): live}
                br.last_seen[port] = 0.0
                with mock.patch.object(br, '_spawn', return_value=replacement) as spawn, \
                     mock.patch.object(br, '_terminate') as terminate, \
                     mock.patch.object(br, '_clear_orphan_listeners'), \
                     mock.patch.object(auto, 'relay_command', return_value=['mock-relay']) as command:
                    br.reap_dead()
                self.assertIs(br.relays[(port, live_protocol)], live)
                self.assertIs(br.relays[(port, dead_protocol)], replacement)
                self.assertEqual(len(br.relays), 2)
                command.assert_called_once_with(port, dead_protocol)
                spawn.assert_called_once_with(['mock-relay'])
                terminate.assert_not_called()

    def test_clear_orphan_listeners_reclaims_only_orphaned_port_relays_via_ps(self):
        auto = self._load_auto()
        br = auto.Bridge()
        ps_output = "\n".join([
            f" 1001     1 /opt/homebrew/bin/socat TCP4-LISTEN:52004,bind=127.0.0.1,reuseaddr,fork TCP:[{auto.PHONE}]:52004,connect-timeout=5",
            f" 1002     1 /opt/homebrew/bin/socat UDP4-LISTEN:52004,bind=127.0.0.1,reuseaddr,fork UDP:[{auto.PHONE}]:52004",
            f" 1003 43305 /opt/homebrew/bin/socat TCP4-LISTEN:52004,bind=127.0.0.1,reuseaddr,fork TCP:[{auto.PHONE}]:52004,connect-timeout=5",
            f" 1004     1 /opt/homebrew/bin/socat TCP4-LISTEN:52005,bind=127.0.0.1,reuseaddr,fork TCP:[{auto.PHONE}]:52005,connect-timeout=5",
            " 1005     1 /opt/homebrew/bin/socat TCP4-LISTEN:52004,bind=127.0.0.1,reuseaddr,fork TCP:[fd00:dead:beef::2]:52004,connect-timeout=5",
        ])

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["ps", "-eo"]:
                return mock.Mock(returncode=0, stdout=ps_output)
            if cmd[:2] == ["ps", "-p"]:
                return mock.Mock(returncode=1, stdout="")
            raise AssertionError(f"unexpected command: {cmd}")

        with mock.patch.object(auto.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(auto.os, "kill") as kill:
            br._clear_orphan_listeners(52004)
        self.assertEqual(kill.call_args_list, [
            mock.call(1001, auto.signal.SIGTERM),
            mock.call(1002, auto.signal.SIGTERM),
        ])

    def test_busy_ports_parses_netstat_established_entries(self):
        auto = self._load_auto(LOCAL_IP="192.168.10.217")
        br = auto.Bridge()
        lines = [
            b"Active Internet connections (including servers)\n",
            b"Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n",
            b"tcp4       0      0  192.168.10.217.62568   *.*                    LISTEN\n",
            b"tcp4       0      0  192.168.10.217.49152   192.168.10.217.59572   ESTABLISHED\n",
            b"tcp4       0      0  192.168.10.217.62568   192.168.10.217.59573   ESTABLISHED\n",
            b"tcp4       0      0  192.168.6.141.62569    192.168.6.1.443        ESTABLISHED\n",
        ]

        async def line_iter():
            for line in lines:
                yield line

        proc = mock.Mock(stdout=line_iter(), wait=mock.AsyncMock(return_value=0))
        with mock.patch.object(auto.asyncio, "create_subprocess_exec",
                               new_callable=mock.AsyncMock, return_value=proc) as create_proc:
            busy = asyncio.run(br._busy_ports())
        create_proc.assert_called_once_with(
            "netstat", "-anW", "-p", "tcp",
            stdout=auto.asyncio.subprocess.PIPE, stderr=auto.asyncio.subprocess.DEVNULL,
        )
        self.assertEqual(busy, {49152, 62568})

    def test_cleanup_keeps_active_prefetch_frontier_while_online(self):
        auto = self._load_auto(PREFETCH='2', IDLE_TTL='600')
        br = auto.Bridge()
        br.control_ok = True
        br.last_real = 100.0
        br.last_real_port = 62575
        br.last_seen = {49800: 100.0, 62575: 100.0, 62576: 100.0, 62577: 100.0, 62578: 100.0}
        br.prefetched = {49800, 62576, 62577, 62578}

        async def busy_ports():
            br.stopping = True
            return set()

        with mock.patch.object(auto.time, 'time', return_value=1000.0), \
             mock.patch.object(auto.asyncio, 'sleep', new_callable=mock.AsyncMock), \
             mock.patch.object(br, '_busy_ports', side_effect=busy_ports), \
             mock.patch.object(br, 'down') as down:
            asyncio.run(br.cleanup_loop())
        self.assertEqual(down.call_args_list, [mock.call(49800), mock.call(62575), mock.call(62578)])

        br.stopping = False
        br.control_ok = False
        with mock.patch.object(auto.time, 'time', return_value=1000.0), \
             mock.patch.object(auto.asyncio, 'sleep', new_callable=mock.AsyncMock), \
             mock.patch.object(br, '_busy_ports', side_effect=busy_ports), \
             mock.patch.object(br, 'down') as down_offline:
            asyncio.run(br.cleanup_loop())
        self.assertEqual(
            down_offline.call_args_list,
            [mock.call(49800), mock.call(62575), mock.call(62576), mock.call(62577), mock.call(62578)],
        )

    def test_renew_advert_republishes_promptly_when_publisher_cleared(self):
        auto = self._load_auto()
        auto.TUNNEL_QUIET_TTL = 300.0
        br = auto.Bridge()
        br.had_tunnel = True
        br.last_tunnel_activity = 1000.0

        def clear_publisher():
            br.publisher = None

        with mock.patch.object(auto, 'Bridge', return_value=br), \
             mock.patch.object(auto.shutil, 'which', return_value='/mock/tool'), \
             mock.patch.object(auto, 'probe_control', return_value=True), \
             mock.patch.object(auto.time, 'time', mock.Mock(side_effect=[1000.0, 1301.0, 1301.0, 1301.0])), \
             mock.patch.object(auto.asyncio, 'sleep', new_callable=mock.AsyncMock,
                               side_effect=[None, None, None]) as sleep, \
             mock.patch.object(br, 'up'), \
             mock.patch.object(br, 'reap_dead'), \
             mock.patch.object(br, 'poll_endpoints', return_value=[]), \
             mock.patch.object(br, 'sweep_tunnel_bands'), \
             mock.patch.object(br, '_terminate'), \
             mock.patch.object(br, 'publish', side_effect=lambda: setattr(br, 'publisher', mock.Mock(poll=mock.Mock(return_value=None)))) as publish, \
             mock.patch.object(br, 'renew_advert', side_effect=clear_publisher), \
             mock.patch.object(br, 'watch', new_callable=mock.AsyncMock), \
             mock.patch.object(br, 'cleanup_loop', new_callable=mock.AsyncMock):
            # Stop on the next health tick after republish
            async def sleep_impl(delay):
                if delay == auto.HEALTH_INTERVAL and publish.call_count >= 2:
                    br.stopping = True
            sleep.side_effect = sleep_impl
            br.poll_due = float('inf')
            async def run():
                loop = asyncio.get_running_loop()
                with mock.patch.object(loop, 'add_signal_handler'):
                    return await auto.main()
            self.assertEqual(asyncio.run(run()), 0)
        self.assertEqual(publish.call_count, 2)
        sleep.assert_any_call(0.5)
