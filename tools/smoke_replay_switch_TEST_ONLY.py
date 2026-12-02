"""Offline browser regression for switching replay files during an evidence lookup."""
import argparse
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import expect, sync_playwright


WEB = Path(__file__).resolve().parents[1] / 'object_grasp' / 'web'
ORIGIN = 'http://localhost'
TRIAL_ID = '20261129_000000_01234567'
SAMPLE = '/TEST_ONLY/sample/trial.json'
PRACTICE = '/TEST_ONLY/practice/trial.json'


def evidence(frame, event, source, color):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><rect width="4" height="4" fill="{color}"/></svg>'
    return dict(ok=True,
                camera=dict(role='palm', frame=frame, received_s=100 + frame,
                            image='data:image/svg+xml,' + quote(svg)),
                feedback=dict(event_number=event, sample_number=1, source=source,
                              clock_id='TEST_ONLY', timestamp=frame, time_unit='s',
                              elapsed_s=frame, channel='contact', value=frame, unit='flag'))


def check(page, agent_js):
    old = evidence(1, 4, 'TEST_ONLY sample', 'red')
    new = evidence(0, 3, 'TEST_ONLY practice', 'blue')
    old_requests, previews, unexpected, errors = [], [], [], []
    sample_batches = [dict(event_number=event, source='TEST_ONLY sample', count=1) for event in (3, 4)]
    practice_batches = [dict(event_number=3, source='TEST_ONLY practice', count=1)]
    idle_state = dict(token='TEST_ONLY', model_classes=[], markers=[], events=[], frame_age_ms=None)

    def route_request(route):
        url = urlsplit(route.request.url)
        if url.netloc == 'localhost':
            if url.path == '/api/state':
                return route.fulfill(json=idle_state)
            if url.path == '/api/do':
                payload = route.request.post_data_json
                action, operation = payload['action'], payload.get('operation')
                if action == 'grasp_offline_sample':
                    practice = payload['practice']
                    return route.fulfill(json=dict(ok=True, trial_id=TRIAL_ID,
                                                   path=PRACTICE if practice else SAMPLE,
                                                   batches=practice_batches if practice else sample_batches,
                                                   pairs=[] if practice else [{'name': '首次接触'}, {'name': '释放'}]))
                if action == 'trial_sync_events' and operation == 'open':
                    old_requests.append(route)
                    return  # Keep the original request pending until the practice path is visible.
                if action == 'trial_sync_events' and operation == 'preview':
                    previews.append(payload)
                    return route.fulfill(json=new if payload['trial_path'] == PRACTICE else old)
            if url.path == '/favicon.ico':
                return route.fulfill(status=204)
            asset = WEB / (url.path.removeprefix('/') or 'index.html')
            if asset.parent == WEB and asset.is_file():
                return route.fulfill(path=agent_js if asset.name == 'agent.js' else asset)
        unexpected.append(route.request.url)
        return route.fulfill(status=404)

    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/*', route_request)
    page.goto(ORIGIN)
    page.wait_for_function("typeof state !== 'undefined' && state?.token === 'TEST_ONLY'")
    page.locator('[data-page="debugCenter"]').click()
    page.locator('#graspReplayEnter').click()
    page.locator('#graspReplaySample').click()
    path = page.locator('#graspReplayTrialPath')
    status = page.locator('#trialSyncStatus')
    form = page.locator('#trialSyncForm')
    expect(path).to_contain_text(SAMPLE)
    expect(status).to_have_text('试验 ' + TRIAL_ID)

    saved = page.get_by_role('button', name='回查「释放」')
    # Observe completion of the real handler, including the stale-response check.
    saved.evaluate("""button => {
        const handle = button.onclick;
        button.onclick = async event => {
            await handle.call(button, event);
            document.body.dataset.testOnlyOldReplyHandled = 'yes';
        };
    }""")
    def is_lookup(req):
        return req.url.endswith('/api/do') and req.post_data_json.get('operation') == 'open'

    with page.expect_request(is_lookup) as lookup:
        saved.click()
    assert lookup.value.post_data_json == dict(action='trial_sync_events', operation='open',
                                              trial_path=SAMPLE, index=1)
    expect(status).to_have_text('正在读取同步事件…')
    expect(form.locator('input:disabled, select:disabled, button:disabled')).to_have_count(7)
    page.locator('#trialSyncPractice').click()
    expect(path).to_contain_text(PRACTICE)
    expect(status).to_have_text('试验 ' + TRIAL_ID)
    expect(form).to_be_visible()

    assert len(old_requests) == 1
    old_requests[0].fulfill(json=old)
    expect(page.locator('body')).to_have_attribute('data-test-only-old-reply-handled', 'yes')
    output = page.locator('#trialSyncEvidence')
    expect(output).to_be_empty()
    controls = form.locator('input, select, button')
    expect(controls).to_have_count(7)
    disabled = [control.get_attribute('id') for control in controls.all() if not control.is_enabled()]
    assert not disabled, f'Practice controls still disabled after old reply: {disabled}'

    page.locator('#trialSyncName').fill('TEST_ONLY contact')
    page.locator('#trialSyncRole').select_option('palm')
    page.locator('#trialSyncFrame').fill('0')
    page.locator('#trialSyncBatch').select_option('3')
    page.locator('#trialSyncSample').fill('1')
    page.locator('#trialSyncPreview').click()
    expect(output).to_contain_text('试验第 3 条事件 · 样本第 1 条 · TEST_ONLY practice')
    image = output.get_by_role('img', name='手心原帧 0')
    expect(image).to_have_attribute('src', new['camera']['image'])
    assert previews == [dict(action='trial_sync_events', operation='preview', trial_path=PRACTICE,
                             pair=dict(trial_id=TRIAL_ID, name='TEST_ONLY contact', role='palm',
                                       frame=0, event_number=3, sample_number=1))]
    assert not unexpected, unexpected
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--agent-js', type=Path, default=WEB / 'agent.js',
                        help='Serve an isolated agent.js for comparison with the same test.')
    args = parser.parse_args()
    with sync_playwright() as api:
        browser = api.chromium.launch(channel='msedge', headless=True)
        try:
            check(browser.new_page(), args.agent_js.resolve(strict=True))
        finally:
            browser.close()
    print('PASS: 7 practice controls enabled, late evidence discarded, preview used the practice path.')


if __name__ == '__main__':
    main()
