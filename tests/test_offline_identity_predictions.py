import pytest

from tools.score_grasp_recording import read_review_input, score_identity_predictions


def identity_prediction_fixture():
    truth = ['same', 'different', 'same', 'same', 'different', 'insufficient', None]
    selection = dict(palm=[1, 2, 10, 12], elbow=[3, 4, 11, 13])
    pairs = []
    for i, decision in enumerate(truth):
        pair = dict(palm=dict(frame=i + 1, target_px=[5, 6]), elbow=dict(frame=i, target_px=[7, 8]))
        if decision is not None:
            pair['target_identity'] = decision
            pair['marker_selection'] = selection
            pair['identity_selection'] = selection
        pairs.append(pair)
    rows = [
        dict(palm_frame=6, elbow_frame=5, decision='same'),
        dict(palm_frame=5, elbow_frame=4, decision=None),
        dict(palm_frame=2, elbow_frame=1, decision='same'),
        dict(palm_frame=3, elbow_frame=2, decision='different'),
        dict(palm_frame=1, elbow_frame=0, decision='same'),
        dict(palm_frame=4, elbow_frame=6, decision='different'),
    ]
    for row in rows:
        row['evidence'] = {role: dict(region=region) for role, region in selection.items()}
    doc = dict(source='TEST_ONLY', predictions=rows)
    indices = dict(palm=range(8), elbow=range(7))
    return pairs, doc, indices


def test_independent_identity_predictions_join_on_both_original_frames():
    pairs, doc, indices = identity_prediction_fixture()
    rows = doc['predictions']
    result = score_identity_predictions(pairs, doc, indices)
    assert result['coverage'] == dict(
        evaluation_pairs=7, prediction_rows=6, matched_pairs=5, missing_pairs=2,
        matched_abstentions=1, unmatched_predictions=[dict(palm_frame=4, elbow_frame=6)],
    )
    assert result['metrics'] == {
        'correct': {'count': 1, 'total': 5},
        'false_match': {'count': 1, 'total': 2},
        'false_split': {'count': 1, 'total': 3},
        'no_decision': {'count': 2, 'total': 5},
        'insufficient': {'count': 1, 'total': 7},
        'unlabelled': {'count': 1, 'total': 7},
        'needs_review': {'count': 0, 'total': 7},
    }
    assert [row['outcome'] for row in result['rows']] == [
        'correct', 'false_match', 'false_split', 'no_decision', 'no_decision', 'insufficient', 'unlabelled',
    ]
    assert result['rows'][3]['prediction_present'] is False
    assert result['rows'][4]['prediction_present'] is True
    old_doc = {**doc, 'predictions': [{k: v for k, v in row.items() if k != 'evidence'} for row in rows]}
    pending = score_identity_predictions(pairs, old_doc, indices)
    assert pending['metrics']['needs_review'] == {'count': 4, 'total': 7}
    assert pending['metrics']['correct'] == {'count': 0, 'total': 1}
    assert pending['rows'][0]['reason'] == 'prediction_selection_missing'
    legacy = [{key: value for key, value in pair.items() if key != 'target_identity'} for pair in pairs]
    assert score_identity_predictions(legacy, doc, indices)['metrics']['unlabelled'] == {'count': 7, 'total': 7}
    with pytest.raises(ValueError, match='重复'):
        score_identity_predictions(pairs, {**doc, 'predictions': rows + [rows[0]]}, indices)


@pytest.mark.parametrize('match', [False, True], ids=['no-overlap', 'full-coverage'])
def test_identity_prediction_coverage_counts_distinct_ordered_pairs(match):
    pairs, doc, indices = identity_prediction_fixture()
    predictions = [
        dict(palm_frame=pair['palm']['frame'], elbow_frame=(i if match else (i + 1) % len(pairs)),
             decision=None, evidence={role: dict(region=region)
                                      for role, region in pairs[0]['marker_selection'].items()})
        for i, pair in enumerate(pairs)
    ]
    report = score_identity_predictions(pairs + [pairs[0]], {**doc, 'predictions': predictions}, indices)
    assert report['coverage'] == dict(
        evaluation_pairs=7, prediction_rows=7, matched_pairs=7 if match else 0,
        missing_pairs=0 if match else 7, matched_abstentions=7 if match else 0,
        unmatched_predictions=[] if match else [
            dict(palm_frame=row['palm_frame'], elbow_frame=row['elbow_frame']) for row in predictions],
    )
    assert report['metrics']['no_decision'] == {'count': 6, 'total': 6}
    assert report['metrics']['insufficient'] == {'count': 1, 'total': 8}


def test_review_sidecar_is_bound_to_recording_not_frame_numbers_alone(tmp_path):
    sidecar = tmp_path / 'predictions.json'
    sidecar.write_text('{"recording": "TEST_ONLY_recording"}', encoding='utf-8')
    assert read_review_input(sidecar, tmp_path / 'TEST_ONLY_recording')['recording'] == 'TEST_ONLY_recording'
    with pytest.raises(ValueError, match='录像不一致'):
        read_review_input(sidecar, tmp_path / 'other')
