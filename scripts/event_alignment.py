"""Common one-to-one time matching for source selection and replay checks."""


def align(a, b, limit):
    """Match repeated laps in order, maximizing count then minimizing total time error."""
    if not a or not b:
        return []
    if len(a) == len(b) == 1:
        return [(0, 0)] if abs(a[0]-b[0]) <= limit else []
    # Backpointers use one byte per cell. Scores need only the previous row.
    n = len(b)
    if n*len(a) > 4_000_000:
        raise ValueError("Too many passes for one bus and stop. Select a service day.")
    steps = bytearray(n*len(a))
    previous = [(0, 0.)]*(n+1)
    for i, t in enumerate(a):
        row = [(0, 0.)]
        for j, u in enumerate(b):
            if previous[j+1] >= row[j]:
                score, step = previous[j+1], 1
            else:
                score, step = row[j], 2
            error = abs(t-u)
            if error <= limit:
                matched = (previous[j][0]+1, previous[j][1]-error)
                if matched > score:
                    score, step = matched, 3
            steps[i*n+j] = step
            row.append(score)
        previous = row
    i, j = len(a), len(b)
    pairs = []
    while i and j:
        step = steps[(i-1)*n+j-1]
        if step == 3:
            pairs.append((i-1, j-1))
        i -= int(step != 2)
        j -= int(step != 1)
    return pairs[::-1]
