"""Realtime session and narration messages used by SUSI Builder."""


def builder_session(voice='marin'):
    return {'expires_after': {'anchor': 'created_at', 'seconds': 60}, 'session': {
        'type': 'realtime', 'model': 'pocket-tts', 'output_modalities': ['audio'], 'tools': [],
        'audio': {'input': {'turn_detection': None},
                  'output': {'format': {'type': 'audio/pcm', 'rate': 24000}, 'voice': voice}},
    }}


def builder_narration(text='Grüße aus Compute.'):
    return {'type': 'response.create', 'response': {
        'conversation': 'none', 'output_modalities': ['audio'], 'instructions': 'Read the user text verbatim.',
        'input': [{'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}],
    }}
