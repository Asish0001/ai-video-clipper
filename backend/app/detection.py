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


def rank_by_type(candidates, clip_type, model_scores):
    """Blend peak strength with transcript and measured visual context."""
    import re

    patterns = {
        'best': r'\b(finally|first time|never|won|winner|incredible|unbelievable|got it|did it|last second)\b',
        'funny': r'\b(laugh(?:ing|ter)?|hilarious|funny|jok(?:e|ing)|prank|what is that|what was that|oh my god|no way)\b',
        'gameplay': r'\b(clutch|knock(?:ed)?|respawn|headshot|squad|boss|ranked|teammate|checkpoint|overtime|round|victory|combo|controller|killstreak|1v[1-9]|cops?|police|wanted|stars?|chase|heist|getaway|crash(?:ed)?|wasted|busted|mission|helicopter|swat|shootout|pursuit)\b',
    }
    reasons = {
        'best': 'Payoff or surprise in dialogue',
        'funny': 'Reaction or humor in dialogue',
        'gameplay': 'Gameplay language in dialogue',
    }
    ranked = []
    for index, candidate in enumerate(candidates):
        words = ' '.join(c['text'] for c in candidate['transcript']).lower()
        cues = set(re.findall(patterns[clip_type], words))
        visual = candidate['visual']
        motion = visual.get('active_motion', 0)
        faces = visual.get('face_frames', 0)
        cuts = visual.get('scene_changes', 0)
        game_result = re.search(r'\b(victory royale|game over|round won|match point|team eliminated|defeat|'
                                r'wasted|busted|mission passed|mission failed|heist complete)\b',
                                visual.get('screen_text', ''), re.IGNORECASE)
        visual_fit = {
            'best': .8 * motion + .15 * min(cuts, 3),
            'funny': .85 * faces,
            'gameplay': .8 * motion * (1 - .5 * faces),
        }[clip_type]
        score = .45 * candidate['score'] + 1.65 * min(len(cues), 3) + visual_fit
        if index in model_scores:
            score += 1.5 * model_scores[index]
        notes = list(candidate['reasons'])
        if clip_type == 'gameplay' and game_result:
            score += 3
            notes.append('Possible game result on screen')
        if cues:
            notes.append(reasons[clip_type])
        if model_scores.get(index, 0) >= 4:
            notes.append('Strong match for selected clip type')
        ranked.append(dict(candidate, score=round(score, 2), reasons=notes))
    return sorted(ranked, key=lambda candidate: candidate['score'], reverse=True)
