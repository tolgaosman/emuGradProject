def compute_statistics(samples):
    total = 0.0
    count = 0
    for value in samples:
        if value >= 0:
            total += value
            count += 1
    if count == 0:
        return 0.0
    return total / count


def filter_above(samples, limit):
    result = []
    for item in samples:
        if item > limit:
            result.append(item)
    return result

