"""合规解释求解器。

实物模型
--------
- 一本书由若干帖（fascicle）按固定次序组成；
- 每帖有 K 层（layer，1 为最外层），每层放一张折叶（实物，即"双叶"）；
- 每张折叶含两张叶（leaf1 / leaf2），每张叶有正面 recto / 反面 verso，
  正反面同属一张实物；
- 每帖共有 4K 个读位，按阅读顺序编号 1..4K：
    第 d 层外叶占读位 2d-1（正面）、2d（反面），
    第 d 层内叶占读位 4K+1-2d（正面）、4K+2-2d（反面）；
- 书脊翻折（orientation = "flipped"）会把同一双叶的内外读位对调：
  leaf1 与 leaf2 互换内/外读位。

合规解释 = 为每帖每层指定（实物, 朝向），使得：
  1. 每个实物恰好出现一次；
  2. 折叶配对（同一实物的两张叶落在书脊翻折相连的一对内外读位上，模型自动保证）；
  3. 全帖顺序成立（每帖每层恰好一张实物，且取自建档时允许的装配顺序）；
  4. 每条证据至少有一个候选（叶、面、读位）在该解释中成立。
"""
from itertools import product

LEAVES = ("leaf1", "leaf2")
SIDES = ("recto", "verso")
ORIENTATIONS = ("normal", "flipped")


class TooManyInterpretations(Exception):
    """合规解释数量超过枚举上限。"""


def position_map(k_layers, layer, orientation):
    """返回 {(leaf, side): 读位}。layer 从 1 计，1 为最外层。"""
    if orientation == "normal":
        outer, inner = "leaf1", "leaf2"
    elif orientation == "flipped":
        outer, inner = "leaf2", "leaf1"
    else:
        raise ValueError(f"未知朝向: {orientation}")
    return {
        (outer, "recto"): 2 * layer - 1,
        (outer, "verso"): 2 * layer,
        (inner, "recto"): 4 * k_layers + 1 - 2 * layer,
        (inner, "verso"): 4 * k_layers + 2 - 2 * layer,
    }


def placement_positions(k_layers, layer, orientation):
    """按读位升序返回 [{"position": .., "leaf": .., "side": ..}, ...]。"""
    pm = position_map(k_layers, layer, orientation)
    return [
        {"position": pos, "leaf": leaf, "side": side}
        for (leaf, side), pos in sorted(pm.items(), key=lambda kv: kv[1])
    ]


def _candidate_holds(interp, k_by_fasc, cand):
    """判断一个证据候选（叶、面、读位）在解释 interp 中是否成立。"""
    layers = interp.get(cand["fascicle_id"])
    if not layers:
        return False
    for layer, (obj, orientation) in layers.items():
        if obj != cand["object_id"]:
            continue
        pm = position_map(k_by_fasc[cand["fascicle_id"]], layer, orientation)
        return pm.get((cand["leaf"], cand["side"])) == cand["position"]
    return False


def enumerate_interpretations(fascicles, orders_by_fascicle, object_ids, evidence, limit=20000):
    """枚举全部合规解释。

    fascicles: [{"id": .., "layers": K}, ...]（调用方已按 seq 固定次序排好）
    orders_by_fascicle: {fascicle_id: [{layer: object_id}, ...]} 建档时允许的装配顺序
    object_ids: 全书实物 id 集合
    evidence: [[candidate, ...], ...]；candidate 含 object_id/leaf/side/fascicle_id/position
    """
    k_by_fasc = {f["id"]: f["layers"] for f in fascicles}
    per_fasc = []
    for f in fascicles:
        arrangements = []
        for order in orders_by_fascicle.get(f["id"], []):
            for oris in product(ORIENTATIONS, repeat=f["layers"]):
                arrangements.append({ly: (order[ly], oris[ly - 1]) for ly in order})
        per_fasc.append((f["id"], arrangements))

    results = []
    for combo in product(*[arrs for _, arrs in per_fasc]):
        placed = [obj for arr in combo for (obj, _) in arr.values()]
        if len(placed) != len(object_ids) or set(placed) != set(object_ids):
            continue  # 每个实物恰好出现一次
        interp = {fid: arr for (fid, _), arr in zip(per_fasc, combo)}
        if all(any(_candidate_holds(interp, k_by_fasc, c) for c in cands) for cands in evidence):
            results.append(interp)
            if len(results) > limit:
                raise TooManyInterpretations()
    return results


def placements_by_object(interps):
    """汇总为 {object_id: {(fascicle_id, layer, orientation), ...}}。"""
    out = {}
    for interp in interps:
        for fid, layers in interp.items():
            for layer, (obj, orientation) in layers.items():
                out.setdefault(obj, set()).add((fid, layer, orientation))
    return out
