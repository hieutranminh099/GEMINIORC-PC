import json
from pathlib import Path

from app.video_dialogue import cue_text, valid_mappings, windows

GOLD=json.loads((Path(__file__).parent/'fixtures/film_dialogue_zh_vi.json').read_text('utf-8'))


def test_scene_and_provider_boundaries_with_identical_omitted_subject():
    rows=[dict(id=str(i),text=g['zh'],start_ms=g['start']*1000,end_ms=g['end']*1000) for i,g in enumerate(GOLD)]
    notes='00:00 | Con nói với mẹ, trong bếp\n00:21 | Bệnh nhân gặp bác sĩ\n00:38 | Cổ trang, sứ giả và tướng quân\n00:51 | Đồng nghiệp trong phim hiện đại'
    groups=list(windows(rows,notes,'小林 = Tiểu Lâm'))
    assert [len(g) for g,c in groups]==[4,3,2,2]
    assert groups[0][0][-1]['text']==groups[1][0][1]['text']=='洗好了。'
    assert groups[0][1]['scene_observation']!=groups[1][1]['scene_observation']
    assert all(not ctx['context'] and not ctx['film_glossary'] for _,ctx in groups[:-1])
    assert groups[-1][1]['film_glossary']=='小林 = Tiểu Lâm'
    for i,(targets,ctx) in enumerate(groups):
        assert [r['id'] for r in targets]==ctx['turn_order']
        assert all('start_ms' not in cue_text(r) for r in targets)
    assert cue_text(dict(id='7',text='小林：没拿。'))['speaker_label']=='小林'
    assert 'speaker_label' not in cue_text(dict(id='8',text='医生，没拿。'))


def test_only_same_scene_prior_turns_and_approved_evidence_cross_batch():
    rows=[dict(id=str(i),text='洗好了。',start_ms=i*1000,end_ms=i*1000+900) for i in range(15)]
    for r in rows[:10]:
        r.update(translation='Tay rửa xong rồi.',quality='user_approved')
    pending=list(windows(rows,'00:12 | Cảnh mới'))
    assert [r['id'] for r in pending[0][0]]==['10','11']
    assert [r['id'] for r in pending[0][1]['context']]==['8','9']
    assert all(r['approved'] for r in pending[0][1]['context'])
    assert not pending[1][1]['context']
    assert valid_mappings([dict(id='10',translation='Một'),dict(id='10',translation='Hai'),
                           dict(id='11',translation='Hợp lệ')],pending[0][0])=={'11':'Hợp lệ'}


def test_directional_relationship_requires_named_participants():
    from app.video_dialogue import relevant_glossary
    glossary='小林 = Tiểu Lâm\n小林→母亲 = con/mẹ\n王爷 = vương gia'
    item=cue_text(dict(id='1',text='小林→母亲：我来洗。'))
    assert (item['speaker_label'],item['listener_label'])==('小林','母亲')
    assert relevant_glossary(glossary,item['text'])=='小林 = Tiểu Lâm\n小林→母亲 = con/mẹ'
    assert relevant_glossary(glossary,'小林：洗好了。')=='小林 = Tiểu Lâm'


def test_quoted_speech_does_not_turn_a_reporting_clause_into_a_name():
    for source in ('她说：“我没拿他的钱。”', '经理问：「谁签的？」', '他回答: "没有。"'):
        assert cue_text(dict(id='q', text=source)) == dict(id='q', text=source)
    assert cue_text(dict(id='q', text='小林：我没拿。'))['speaker_label'] == '小林'
