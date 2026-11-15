"""Bounded-memory signal extraction and local-baseline candidate ranking."""
import numpy as np


def normalize(values, radius=15):
    a = np.asarray(values, dtype=float)
    result = np.zeros(len(a))
    floor = max(float(np.percentile(a, 75)-np.percentile(a, 25)) * .15, .001) if len(a) else .001
    for i, value in enumerate(a):
        neighborhood = a[max(0, i-radius):min(len(a), i+radius+1)]
        baseline = np.median(neighborhood)
        spread = max(float(np.median(abs(neighborhood-baseline))) * 1.4826,
                     floor)
        result[i] = min(10, max(0, (value-baseline)/spread))
    return result


def rank(audio, chat, duration, settings):
    signals = []
    if audio is not None:
        signals.append((normalize(audio), settings['audio_weight'], 'Audio activity increased'))
    if chat is not None:
        signals.append((normalize(chat), settings['chat_weight'], 'Visible chat activity increased'))
    if not signals or sum(s[1] for s in signals) <= 0:
        return []
    size = min(len(s[0]) for s in signals)
    if size == 0:
        return []
    score = sum(s[0][:size]*s[1] for s in signals)/sum(s[1] for s in signals)
    # Reject isolated one-second spikes before smoothing sustained activity.
    padded = np.pad(score, (1, 1), mode='constant')
    score = np.median(np.stack([padded[:size],padded[1:size+1],padded[2:size+2]]),axis=0)
    score = np.convolve(score, np.ones(2)/2, mode='same')[:size]
    threshold = 1 + (1-settings['sensitivity'])*4
    candidates = []
    for i in np.argsort(score)[::-1]:
        if score[i] < threshold:
            break
        event = min(float(i)+.5, duration)
        length = min(settings['max_length'], max(settings['min_length'], settings['before']+settings['after']))
        start = max(0, event-settings['before'])
        end = min(duration, start+length)
        start = max(0, end-length)
        if any(min(end,c['end'])-max(start,c['start']) > 0 for c in candidates):
            continue
        reasons = [s[2] for s in signals if s[0][i] >= threshold]
        if len(reasons) == 2:
            reasons = ['Audio and chat activity peaked together']
        candidates.append(dict(start=start,end=end,event=event,score=round(float(score[i]),2),reasons=reasons or ['Sustained activity near this moment']))
        if len(candidates) >= settings['count']:
            break
    return candidates
