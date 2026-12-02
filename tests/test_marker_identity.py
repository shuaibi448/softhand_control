from pathlib import Path

import cv2
import numpy as np
import pytest

from object_grasp.marker_identity import DICTIONARY, generate_predictions
from object_grasp.recording import FrameRecording
from object_grasp.recording_review import RecordingReview, save_json
from tools.score_grasp_recording import ROLES, make_labels, read_json, score_identity_predictions


EXPECTED = ['same', 'different', 'same', None, 'same', 'different', None, None, None, None]


def marker_fixture(folder):
    recording = folder / 'aruco_recording_TEST_ONLY'
    dictionary = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, DICTIONARY))
    markers = {number: cv2.aruco.generateImageMarker(dictionary, number, 40)
               for number in (7, 19, 33)}
    settings = {'window_ms': 50, 'roles': {}, 'test_only': True}
    images, selections, centers = {}, {}, {}
    for role in ROLES:
        recorder = FrameRecording(recording / role, 'video', 10.)
        settings['roles'][role] = dict(source='video', detector='hsv', colour='green')
        for number in range(len(EXPECTED) + (role == 'palm')):
            i = max(0, number - (role == 'palm'))
            x = (78, 114, 196, 225, 241, 241, 241, 241, 241, 241)[i]
            if role == 'elbow':
                x = 320 - x
            image = np.full((244, 320, 3), 41, dtype=np.uint8)
            objects = [(x, 78), (320 - x, 164)]
            for identity, (cx, cy) in enumerate(objects):
                cv2.rectangle(image, (cx - 35, cy - 32), (cx + 35, cy + 32), (67, 165, 78), -1)
                cv2.rectangle(image, (cx - 23, cy - 23), (cx + 22, cy + 22), (255, 255, 255), -1)
                image[cy-20:cy+20, cx-20:cx+20] = markers[(7, 19)[identity]][:, :, None]
            if i == 3 and role == 'elbow':
                cv2.rectangle(image, (x - 27, 51), (x + 27, 105), (125, 125, 125), -1)
            if i == 6:
                for cx, cy in objects:
                    cv2.rectangle(image, (cx - 26, cy - 26), (cx + 26, cy + 26), (125, 125, 125), -1)
                cv2.rectangle(image, (137, 171), (182, 216), (255, 255, 255), -1)
                image[174:214, 140:180] = markers[33][:, :, None]
            cv2.putText(image, f'TEST_ONLY {role} frame {number}', (6, 23),
                        cv2.FONT_HERSHEY_SIMPLEX, .54, (245, 245, 245), 1, cv2.LINE_AA)
            stamp = i + 1 + (.01 if role == 'palm' else 0)
            recorder.write(image, stamp if number or role == 'elbow' else .1, 'TEST_ONLY', number + 1, 1)
            images[role, number] = image
            identity = int(role == 'elbow' and i in (1, 5, 6, 7))
            cx, cy = objects[identity]
            centers[i, role] = [cx, cy]
            if i == 8 and role == 'palm':
                region = None
            elif i == 7 and role == 'elbow':
                region = [20, 42, 300, 201]
            elif i == 9 and role == 'palm':
                region = [cx, cy - 30, cx + 31, cy + 30]
            else:
                region = [cx - 31, cy - 30, cx + 31, cy + 30]
            selections.setdefault(f'{i+1}:{i}', {})[role] = region
        recorder.close('TEST_ONLY')
        assert not recorder.error
    save_json(recording / 'session.json', settings)
    legacy = make_labels(recording, len(EXPECTED))
    legacy['recording'] = recording.name
    assert [(pair['palm']['frame'], pair['elbow']['frame']) for pair in legacy['pairs']] == [
        (i + 1, i) for i in range(len(EXPECTED))]
    old = folder / 'legacy_TEST_ONLY.json'
    save_json(old, legacy)
    truth = ['same', 'different', 'same', 'insufficient', 'same', 'different', 'different', 'different', None, 'same']
    for i, (pair, decision) in enumerate(zip(legacy['pairs'], truth)):
        if decision:
            pair['target_identity'] = decision
        if decision in ('same', 'different'):
            for role in ROLES:
                pair[role]['target_px'] = centers[i, role]
    labels = folder / 'labels_TEST_ONLY.json'
    save_json(labels, legacy)
    return recording, images, selections, old, labels


def test_marker_predictions_decode_originals_and_explain_abstentions(tmp_path):
    recording, _, selections, _, labels = marker_fixture(tmp_path)
    review = RecordingReview(tmp_path / 'review_TEST_ONLY')
    pairs = [(i + 1, i) for i in range(len(EXPECTED))]
    _, paths, indices = review._load(read_json(labels), recording)
    doc = generate_predictions(str(recording), pairs, selections, paths, indices)
    rows = doc['predictions']
    assert [row['decision'] for row in rows] == EXPECTED
    assert doc['dictionary'] == DICTIONARY and doc['version']
    assert rows[3]['evidence']['elbow']['reason'] == 'no_marker'
    assert rows[5]['evidence']['elbow']['marker_id'] == 19
    assert [(m['id'], m['relation']) for m in rows[5]['evidence']['elbow']['markers'] if m['id'] == 7] == [(7, 'outside')]
    for role in ROLES:
        assert rows[6]['evidence'][role]['reason'] == 'no_marker'
        assert [(m['id'], m['relation']) for m in rows[6]['evidence'][role]['markers']] == [(33, 'outside')]
    for i, role, reason in [(7, 'elbow', 'multiple_markers'), (8, 'palm', 'unclear_target'),
                             (9, 'palm', 'boundary_marker')]:
        assert rows[i]['evidence'][role]['reason'] == reason
    labelled = read_json(labels)['pairs']
    for i, pair in enumerate(labelled):
        pair['marker_selection'] = pair['identity_selection'] = selections[f'{i+1}:{i}']
    result = score_identity_predictions(labelled, doc, indices)
    assert result['metrics']['correct'] == {'count': 5, 'total': 8}
    assert result['metrics']['no_decision'] == {'count': 3, 'total': 8}
    assert [row['index'] for row in result['rows']] == list(range(len(EXPECTED)))


def test_review_original_images_use_role_frame_numbers_without_changing_progress(tmp_path):
    recording, _, _, _, labels = marker_fixture(tmp_path)
    review = RecordingReview(tmp_path / 'review_TEST_ONLY')
    before = review.dispatch('import', {'path': str(labels)})['review']
    label_path = Path(before['labels_path'])
    saved = label_path.read_bytes()
    for role, number in (('palm', 4), ('elbow', 6)):
        expected = cv2.VideoCapture(str(recording / role / 'frames.avi'))
        try:
            for _ in range(number + 1):
                ok, frame = expected.read()
                assert ok
        finally:
            expected.release()
        png = review.original_image(before['id'], number, role)
        actual = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
        np.testing.assert_array_equal(actual, frame)
    with pytest.raises(ValueError, match='手肘原录像第 10 帧超出时间索引范围'):
        review.original_image(before['id'], 10, 'elbow')
    assert review.dispatch('resume', {})['review'] == before
    assert label_path.read_bytes() == saved
    current = review.dispatch('import', {'path': str(labels)})['review']
    assert current['id'] != before['id']
    with pytest.raises(ValueError, match='找不到当前评测会话'):
        review.original_image(before['id'], 4, 'palm')


def test_marker_prediction_review_keeps_selection_separate_and_invalidates_edited_results(tmp_path):
    _, _, selections, old, labels = marker_fixture(tmp_path)
    review_path = tmp_path / 'review_TEST_ONLY'
    review = RecordingReview(review_path)
    outputs = []
    for path in (old, labels):
        state = review.dispatch('import', {'path': str(path)})['review']
        ident = {'id': state['id']}
        for role in ROLES:
            review.dispatch('marker_target', {**ident, 'index': 0, 'role': role, 'frame': state['frames'][role]['number'],
                                              'region': selections['1:0'][role]})
        generated = review.dispatch('generate_predictions', ident)['review']
        outputs.append(read_json(Path(generated['prediction_path'])))
        assert generated['prediction_row']['decision'] == 'same'
        saved = read_json(Path(state['labels_path']))['pairs']
        assert [{k: v for k, v in pair.items() if k not in ('marker_selection', 'identity_needs_review')}
                for pair in saved] == read_json(path)['pairs']
        assert review.dispatch('position', {**ident, 'index': 1, 'role': 'palm'})['review']['prediction_row'][
            'evidence']['palm']['reason'] == 'no_selection'
    assert outputs[0] == outputs[1]
    resumed = RecordingReview(review_path)
    state = resumed.dispatch('resume', {})['review']
    assert state['prediction_row']['decision'] is None
    edited = resumed.dispatch('marker_target', {'id': state['id'], 'index': 1, 'frame': 2, 'role': 'palm',
                                                'region': selections['2:1']['palm']})
    assert edited['review']['prediction_path'] == state['prediction_path']
    assert edited['review']['identity_review_reason'] == 'selection_changed'
    assert edited['result'] is None


def test_changed_region_stays_pending_until_explicit_confirmation(tmp_path):
    _, _, selections, _, labels = marker_fixture(tmp_path)
    service = RecordingReview(tmp_path / 'review_TEST_ONLY')
    state = service.dispatch('import', {'path': str(labels)})['review']
    args = dict(id=state['id'], index=0)
    elbow = selections['1:0']['elbow']

    def select(role, region):
        return service.dispatch('marker_target', dict(args, role=role, frame=state['frames'][role]['number'],
                                                      region=region))

    select('palm', selections['1:0']['palm'])
    select('elbow', elbow)
    service.dispatch('target_identity', dict(args, decision='same'))
    service.dispatch('generate_predictions', args)
    baseline = service.dispatch('score', args)['result']['identity_predictions']
    assert baseline['metrics']['correct'] == {'count': 1, 'total': 1}
    assert select('elbow', elbow)['result']['identity_predictions'] == baseline
    select('elbow', [47, 134, 109, 194])
    reverted = select('elbow', elbow)
    assert reverted['review']['target_identity'] == 'same'
    assert reverted['review']['identity_review_reason'] == 'selection_changed'
    service = RecordingReview(service.folder)
    pending = service.dispatch('score', args)['result']['identity_predictions']
    assert pending['metrics']['correct'] == {'count': 0, 'total': 0}
    assert pending['rows'][0]['reason'] == 'selection_changed'
    confirmed = service.dispatch('target_identity', dict(args, decision='same'))['review']
    assert confirmed['identity_review_reason'] is None
    assert confirmed['identity_history'][-1]['selection']['elbow'] == elbow
    assert service.dispatch('score', args)['result']['identity_predictions'] == baseline


def test_clear_generated_predictions_preserves_session_and_historical_files(tmp_path):
    _, _, selections, _, labels = marker_fixture(tmp_path)
    service = RecordingReview(tmp_path / 'review_TEST_ONLY')
    review = service.dispatch('import', {'path': str(labels)})['review']
    args = {'id': review['id']}
    review = service.dispatch('position', dict(args, index=1, role='elbow', field='axis'))['review']
    service.dispatch('marker_target', dict(args, index=1, role='elbow', frame=1, region=selections['2:1']['elbow']))
    prediction = service.dispatch('generate_predictions', args)['review']
    baseline = service.dispatch('score', args)
    paths = [Path(review['labels_path']), Path(prediction['prediction_path']), Path(baseline['result']['path'])]
    contents = [path.read_bytes() for path in paths]

    with pytest.raises(ValueError, match='重新进入录像评测'):
        service.dispatch('clear_predictions', {'id': 'another-session'})
    assert service.dispatch('resume', {}) == baseline
    cleared = service.dispatch('clear_predictions', args)
    assert cleared['result'] is None
    for key in ('prediction_source', 'prediction_details', 'prediction_path', 'prediction_row'):
        assert cleared['review'][key] is None
    for key in ('id', 'index', 'role', 'field', 'frames', 'target_identity', 'labels_path'):
        assert cleared['review'][key] == baseline['review'][key]

    service = RecordingReview(service.folder)
    assert service.dispatch('resume', {}) == cleared
    labels_only = service.dispatch('score', args)
    assert labels_only['result']['identity_predictions'] is None
    assert service.dispatch('clear_predictions', args) == labels_only
    assert [path.read_bytes() for path in paths] == contents
