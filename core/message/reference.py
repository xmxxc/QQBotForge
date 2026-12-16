"""Reference fields shared by ingress checks and chat history previews."""

from urllib.parse import parse_qs

_SCENE_KEYS = ('ref_msg_idx', 'ref_msg_id', 'reference_id', 'message_reference_id')


def scene_reference_ids(scene):
    if not isinstance(scene, dict):
        return
    ext = scene.get('ext') or []
    for item in ext if isinstance(ext, list) else [ext]:
        if isinstance(item, str):
            values = parse_qs(item.split('?', 1)[-1])
            for key in _SCENE_KEYS:
                yield from values.get(key, ())


def explicit_reference_ids(payload):
    reference = payload.get('message_reference')
    if isinstance(reference, dict):
        yield from _reference_ids(reference, ('message_id', 'msg_idx', 'msg_id', 'id'))
    yield from _reference_ids(payload, ('message_reference_id', 'reference_message_id'))


def _reference_ids(mapping, keys):
    for key in keys:
        value = mapping.get(key)
        if type(value) in (str, int) and value:
            yield str(value)


def reference_elements(data):
    elements = data.get('msg_elements')
    return elements if isinstance(elements, list) else []


def element_reference_ids(element):
    yield from _reference_ids(element, ('msg_idx', 'msg_id', 'id', 'message_id'))
