import json
from pathlib import Path
import numpy as np
import dorna2.pose as pose


class Calibration:
    def __init__(self, name: str, file_path=None):
        """
        name: label for this calibration set.
        file_path: storage file. When None (bare harness, no project
        folder), falls back to <name>.json in Path.cwd().

        File format:
          {
            "data": {
              "recipe_name": [ {"raw":[...],"corrected":[...]}, ... ]
              (a point from a multi-yaw probe calibration also has "j5": deg,
               the wrist correction added after IK; see j5())
            },
            "delta": {
              "recipe_name": [dx, dy, dz]
            }
          }

        Pose format (len=6):
          [x, y, z, a, b, c] where [a,b,c] is rotation vector in degrees (axis * angle_deg)
        """
        self.name = str(name)
        self.file_path = Path(file_path) if file_path else (Path.cwd() / f"{self.name}.json")

        if self.file_path.exists():
            with open(self.file_path, "r") as f:
                obj = json.load(f)

            # minimal backward support:
            # - if file is old style { "recipe": [points], ... }, treat that as data
            if isinstance(obj, dict) and "data" in obj:
                self.calibration_data = obj.get("data", {}) or {}
                self.calibration_delta = obj.get("delta", {}) or {}
            else:
                self.calibration_data = obj if isinstance(obj, dict) else {}
                self.calibration_delta = {}
        else:
            self.calibration_data = {}
            self.calibration_delta = {}

    def _as_pose6(self, values, name="values"):
        v = np.array(values, dtype=float)
        if v.size != 6:
            raise ValueError(f"{name} must be length 6, got {v.size}")
        return v

    def _as_vec3(self, values, name="values"):
        v = np.array(values, dtype=float)
        if v.size != 3:
            raise ValueError(f"{name} must be length 3, got {v.size}")
        return v

    def _save(self):
        obj = {
            "data": self.calibration_data,
            "delta": self.calibration_delta,
        }
        with open(self.file_path, "w") as f:
            json.dump(obj, f, indent=2, separators=(",", ": "))

    def set_delta(self, delta_xyz, dict_name="default"):
        """
        Set per-recipe delta [dx,dy,dz] which is added to XYZ during interpolation.
        """
        dict_name = str(dict_name)
        d = self._as_vec3(delta_xyz, "delta_xyz")
        self.calibration_delta[dict_name] = [float(d[0]), float(d[1]), float(d[2])]
        self._save()

    def get_delta(self, dict_name="default"):
        """
        Get per-recipe delta [dx,dy,dz]. Defaults to [0,0,0].
        """
        dict_name = str(dict_name)
        d = self.calibration_delta.get(dict_name, [0.0, 0.0, 0.0])
        v = np.array(d, dtype=float).reshape(-1)
        if v.size != 3:
            return [0.0, 0.0, 0.0]
        return [float(v[0]), float(v[1]), float(v[2])]

    def add_point(self, raw_values, corrected_values, threshold=1e-3, dict_name="default", j5=None):
        """
        Adds or updates a calibration point in calibration_data[dict_name].
        Replaces an existing point if raw_values are close (6D Euclidean norm).
        Also ensures calibration_delta[dict_name] exists with default [0,0,0].

        j5: optional wrist correction in degrees, measured by a multi-yaw
        probe calibration — added to j5 after IK near this point (see
        ``j5``). None stores no "j5" key, and the point corrects nothing
        on the wrist.
        """
        dict_name = str(dict_name)

        raw_arr = self._as_pose6(raw_values, "raw_values")
        corr_arr = self._as_pose6(corrected_values, "corrected_values")

        if dict_name not in self.calibration_data:
            self.calibration_data[dict_name] = []
            self.calibration_delta[dict_name] = [0.0, 0.0, 0.0]

        entry_new = {"raw": raw_arr.tolist(), "corrected": corr_arr.tolist()}
        if j5 is not None:
            entry_new["j5"] = float(j5)

        updated = False
        for i, entry in enumerate(self.calibration_data[dict_name]):
            entry_raw = np.array(entry["raw"], dtype=float)
            if np.linalg.norm(entry_raw - raw_arr) < threshold:
                self.calibration_data[dict_name][i] = entry_new
                updated = True
                break

        if not updated:
            self.calibration_data[dict_name].append(entry_new)

        self._save()

    def clear_point(self, raw_values, threshold=1e-3, dict_name="default"):
        """Removes one point (if close) in calibration_data[dict_name] using 6D Euclidean norm."""
        dict_name = str(dict_name)

        if dict_name not in self.calibration_data or not self.calibration_data[dict_name]:
            return

        raw_arr = self._as_pose6(raw_values, "raw_values")

        kept = []
        for p in self.calibration_data[dict_name]:
            p_raw = np.array(p["raw"], dtype=float)
            if np.linalg.norm(p_raw - raw_arr) >= threshold:
                kept.append(p)

        self.calibration_data[dict_name] = kept
        self._save()

    def clear_all(self, dict_name=None):
        """
        If dict_name is provided, clears only that dict and resets its delta to [0,0,0].
        If dict_name is None, clears all dictionaries AND deltas.
        """
        if dict_name is None:
            self.calibration_data = {}
            self.calibration_delta = {}
        else:
            dict_name = str(dict_name)
            self.calibration_data[dict_name] = []
            self.calibration_delta[dict_name] = [0.0, 0.0, 0.0]
        self._save()

    # -------------------- pose helpers (quaternion) --------------------

    def _abc_to_quat(self, abc_deg):
        R = pose.abc_to_rmat(abc_deg)
        return pose.rmat_to_quat(R)

    def _quat_to_abc(self, quat):
        R = pose.quat_to_rmat(quat)
        return pose.rmat_to_abc(R)

    def _quat_conj(self, q):
        q = np.array(q, dtype=float)
        return [-float(q[0]), -float(q[1]), -float(q[2]), float(q[3])]

    def _quat_normalize(self, q):
        q = np.array(q, dtype=float)
        n = float(np.linalg.norm(q))
        if n < 1e-12:
            return [0.0, 0.0, 0.0, 1.0]
        q = q / n
        return [float(q[0]), float(q[1]), float(q[2]), float(q[3])]

    def _slerp_shortest(self, q1, q2, t):
        # ensure shortest arc (q and -q represent same rotation)
        if pose.quat_dot(q1, q2) < 0.0:
            q2 = [-q2[0], -q2[1], -q2[2], -q2[3]]
        return pose.quat_slerp(q1, q2, t)

    def _blend_quats_weighted(self, quats, weights):
        """
        Weighted blend on unit quaternions using repeated SLERP:
          q = slerp(q, qi, wi/(w_sum+wi))
        """
        idx = int(np.argmax(weights))
        q = self._quat_normalize(quats[idx])
        w_sum = float(weights[idx])

        for i, wi in enumerate(weights):
            wi = float(wi)
            if i == idx or wi <= 0.0:
                continue
            alpha = wi / (w_sum + wi)
            q = self._slerp_shortest(q, self._quat_normalize(quats[i]), alpha)
            q = self._quat_normalize(q)
            w_sum += wi

        return q

    # -------------------- interpolation --------------------

    @staticmethod
    def _weights(q_xyz, raw_mat, threshold, power):
        """Blend weights of the points for a query at ``q_xyz``: inverse
        distance in XYZ, one-hot on an exact hit; None if they degenerate."""
        d = np.linalg.norm(raw_mat[:, :3] - q_xyz[None, :], axis=1)
        i_min = int(np.argmin(d))
        if d[i_min] < threshold:
            w = np.zeros(len(d))
            w[i_min] = 1.0
            return w
        w = 1.0 / np.power(d, power)
        w_sum = float(w.sum())
        if w_sum <= 0.0 or not np.isfinite(w_sum):
            return None
        return w / w_sum

    def has_j5(self, dict_name="default"):
        """True if any point under ``dict_name`` carries a j5 correction."""
        return any("j5" in p for p in self.calibration_data.get(str(dict_name)) or [])

    def j5(self, raw_values, threshold=1e-3, power=2.0, dict_name="default"):
        """Wrist correction (degrees) to ADD to j5 after IK for a target at
        ``raw_values`` (its nominal world pose): the points' measured j5
        corrections blended with the same weights as ``interpolate``. A point
        without one counts as 0, so data with no j5 anywhere returns 0.0."""
        pts = self.calibration_data.get(str(dict_name)) or []
        if not any("j5" in p for p in pts):
            return 0.0
        raw_in = self._as_pose6(raw_values, "raw_values")
        raw_mat = np.array([p["raw"] for p in pts], dtype=float)
        w = self._weights(raw_in[:3], raw_mat, threshold, power)
        if w is None:
            return 0.0
        return float(sum(wi * float(p.get("j5", 0.0)) for wi, p in zip(w, pts)))

    def interpolate(self, raw_values, threshold=1e-3, power=2.0, dict_name="default", calibrate_abc=False):
        """
        Correct a world pose from the calibration points under ``dict_name``.

        Each point i is a measured rigid motion of the component: it was
        at ``raw_i`` and the probe found it at ``corr_i``, i.e. turned by
        dR_i = R_corr_i * R_raw_i^T and moved. Point i predicts where the
        query really is:

          calibrate_abc=True   p_i = corr_i + dR_i * (q - raw_i)
                               (the query turns WITH the component about
                               the calibrated anchor — position and
                               orientation get the same rotation)
          calibrate_abc=False  p_i = q + (corr_i - raw_i)
                               (shift only; orientation untouched)

        The predictions are blended by inverse distance in XYZ (one-hot
        when the query sits on a point), the orientation by the same
        weights on dR_i, then the per-recipe delta_xyz is added.
        """
        dict_name = str(dict_name)

        raw_in = self._as_pose6(raw_values, "raw_values")

        if dict_name not in self.calibration_data or not self.calibration_data[dict_name]:
            return [float(x) for x in raw_in]

        delta_xyz = np.array(self.calibration_delta.get(dict_name, [0.0, 0.0, 0.0]), dtype=float).reshape(-1)
        if delta_xyz.size != 3:
            delta_xyz = np.array([0.0, 0.0, 0.0], dtype=float)

        raw_mat = np.array([p["raw"] for p in self.calibration_data[dict_name]], dtype=float)
        corr_mat = np.array([p["corrected"] for p in self.calibration_data[dict_name]], dtype=float)

        q_xyz = raw_in[:3]
        w = self._weights(q_xyz, raw_mat, threshold, power)
        if w is None:
            return [float(x) for x in raw_in]

        if not calibrate_abc:
            out_xyz = q_xyz + (w[:, None] * (corr_mat[:, :3] - raw_mat[:, :3])).sum(axis=0) + delta_xyz
            return [float(x) for x in out_xyz] + [float(x) for x in raw_in[3:6]]

        # per-point rigid motion: rotation delta (world frame) + its prediction
        deltas, preds = [], []
        for i in range(raw_mat.shape[0]):
            q_raw_i = self._quat_normalize(self._abc_to_quat(raw_mat[i, 3:6].tolist()))
            q_corr_i = self._quat_normalize(self._abc_to_quat(corr_mat[i, 3:6].tolist()))
            # dq = q_corr * inv(q_raw) ; for unit quat, inv = conj
            dq = self._quat_normalize(pose.quat_mul(q_corr_i, self._quat_conj(q_raw_i)))
            deltas.append(dq)
            dR = np.array(pose.quat_to_rmat(dq), dtype=float)
            preds.append(corr_mat[i, :3] + dR @ (q_xyz - raw_mat[i, :3]))

        out_xyz = (w[:, None] * np.array(preds)).sum(axis=0) + delta_xyz

        q_query = self._quat_normalize(self._abc_to_quat(raw_in[3:6].tolist()))
        dq_blend = self._blend_quats_weighted(deltas, w.tolist())
        q_out = self._quat_normalize(pose.quat_mul(dq_blend, q_query))
        out_abc = self._quat_to_abc(q_out)

        return [float(out_xyz[0]), float(out_xyz[1]), float(out_xyz[2]),
                float(out_abc[0]), float(out_abc[1]), float(out_abc[2])]