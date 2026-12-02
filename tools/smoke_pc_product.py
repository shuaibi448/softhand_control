"""Headless Edge acceptance against an isolated workbench. Uses the physical entry point without opening cameras or sending motion."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]


def serve(folder):
    sys.path.insert(0, str(ROOT))
    from object_grasp import app
    app.ROOT = folder
    workbench = app.Workbench()
    server = app.make_server(workbench)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f'http://127.0.0.1:{server.server_port}', flush=True)
    try:
        sys.stdin.readline()
    finally:
        workbench.close()
        server.shutdown()
        server.server_close()


def check(url, folder):
    from playwright.sync_api import sync_playwright
    errors = []
    with sync_playwright() as api:
        browser = api.chromium.launch(channel='msedge', headless=True)
        page = browser.new_page()
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.goto(url)
        page.wait_for_function('typeof state !== "undefined" && state?.hand_bench')
        assert page.locator('#agent').is_visible() and not page.evaluate('state.hand_bench.connected')
        assert page.locator('#agentStartManual,#scenario,[value="demo"]').count() == 0
        def action_response(action):
            return lambda r: (r.url.endswith('/api/do') and r.request.method == 'POST'
                              and r.request.post_data_json.get('action') == action)

        with page.expect_response(action_response('hand_ports')) as found:
            page.locator('#handPorts').click()
        assert found.value.ok
        ports = found.value.json()['ports']
        page.wait_for_function("n => document.querySelectorAll('#handPort option').length === n", arg=len(ports))
        if not ports:
            page.get_by_text('未发现串口。接入软体手控制板，确认驱动后再刷新。').wait_for()
        page.locator('#trialReport').click()
        page.wait_for_function("document.getElementById('trialOutput').textContent.includes('groups')")
        assert json.loads(page.locator('#trialOutput').inner_text())['groups'] == []
        with page.expect_response(action_response('physical_preview')) as rejected:
            page.locator('#trialStart').click()
        assert not rejected.value.ok and '真实相机' in rejected.value.json()['error']
        page.locator('#toast.error').filter(has_text='真实相机').wait_for()
        assert not page.evaluate('state.hand_bench.connected || state.physical_trial')
        for role, index in [('palm', 0), ('elbow', 4)]:
            page.locator('#preferredCamera').select_option(role)
            page.wait_for_function('r => state.camera_preferences.role === r', arg=role)
            page.locator('#preferredCameraBind').click()
            assert page.locator('#cameraSettingsTarget').input_value() == role+'Camera'
            page.locator('#'+role+'Camera').fill(str(index))
            page.locator('#'+role+'CameraResolution').select_option('1280x720')
            with page.expect_response(action_response('camera_bind')) as saved:
                page.locator('#cameraApply').click()
            assert saved.value.ok
            page.wait_for_function('r => state.camera_preferences.bindings[r] !== undefined', arg=role)
        page.reload()
        page.wait_for_function("document.getElementById('preferredCamera').value === 'elbow'")
        assert page.locator('#preferredCameraOpen').is_enabled()
        assert page.locator('#camera').input_value() == '4' and page.locator('#calRole').input_value() == 'elbow'
        assert page.locator('#cameraResolution').input_value() == '1280x720'
        page.locator('#preferredCamera').select_option('palm')
        page.wait_for_function("document.getElementById('calRole').value === 'palm'")
        assert page.locator('#camera').input_value() == '0' and page.locator('#calCamera').input_value() == '0'
        independent = browser.new_page()
        independent.goto(url)
        independent.wait_for_function("document.getElementById('preferredCamera').value === 'palm'")
        assert independent.locator('#elbowCamera').input_value() == '4'
        assert not independent.evaluate('state.running || state.dual.active || state.hand_bench.connected')
        independent.locator('[data-page="intrinsics"]').click()
        independent.locator('#calRole').select_option('elbow')
        page.wait_for_function("document.getElementById('preferredCamera').value === 'elbow'")
        assert page.locator('#camera').input_value() == '4'
        # Verify the UI's exact open request without targeting an arbitrary device on the test PC.
        with page.expect_request(lambda req: req.url.endswith('/api/do') and req.post_data_json.get('action') == 'start') as opening:
            page.route('**/api/do', lambda route: route.abort() if route.request.post_data_json.get('action') == 'start' else route.continue_())
            page.locator('#preferredCameraOpen').click()
        payload = opening.value.post_data_json
        assert (payload['camera_role'], payload['camera'], payload['resolution']) == ('elbow', 4, '1280x720')
        page.unroute('**/api/do')
        independent.close()
        page.locator('[data-page="dual"]').click()
        assert all(page.locator('#'+r+'Source').input_value() == 'camera' for r in ['palm','elbow'])
        page.locator('[data-page="observe"]').click()
        assert page.locator('#source').input_value() == 'camera'
        browser.close()
    assert not errors, errors
    result = dict(checks=['real grasp landing page', 'camera defaults', 'real serial enumeration',
                          'disconnected start refused', 'physical trial report', 'role and device selection',
                          'role restored on reload and in a new browser context', 'open targets selected device'], page_errors=errors)
    (folder/'edge.json').write_text(json.dumps(result, indent=2),encoding='utf-8')
    print(folder)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--service',type=Path)
    args=parser.parse_args()
    if args.service:
        return serve(args.service)
    folder=ROOT/'logs'/('pc_edge_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    folder.mkdir(parents=True)
    python=Path.home()/'miniconda3/envs/shoushi/python.exe'
    env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', MPLCONFIGDIR=str(ROOT/'logs/matplotlib_cache'))
    env['PATH']=str(python.parent/'Library/bin')+os.pathsep+env['PATH']
    with subprocess.Popen([str(python),'-s','-X','utf8','-B',__file__,'--service',str(folder)],
                          cwd=ROOT,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf-8') as proc:
        try:
            url=proc.stdout.readline().strip()
            if not url.startswith('http://127.0.0.1:'):
                raise RuntimeError('工作台未能启动：'+url)
            check(url,folder)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()


if __name__=='__main__':
    main()
