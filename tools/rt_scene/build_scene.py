"""Build a ray-tracing scene (Mitsuba XML + PLY meshes, as Sionna RT loads it) from tiled building models.

Input is a tiled building dataset with a tile index (vector file with one polygon per tile and a
download URL per tile) and per-tile OBJ archives, e.g. the national 3D building dataset named in a
dataset config. Whole tiles are downloaded (never bbox queries to the provider), cached, and only
the buildings inside the requested window are kept.

Geometry: the scene is flat. Every building is set on the ground plane z = 0 by subtracting its own
lowest vertex, so roof heights are heights above local ground. This is adequate for flat terrain;
hilly terrain needs a terrain mesh instead (not implemented).

    python build_scene.py --config dataset.yaml --window x0,y0,x1,y1 --lod 12 --out scene_dir

Coordinates in the window and the tile index are in the dataset's projected CRS (metres). The scene
origin is the window's lower-left corner; scene.json records it so results can be put back.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import pathlib
import struct
import urllib.request
import zipfile

import numpy as np
import yaml


def read_tile_index(path: str, url_field: str, id_field: str):
    import pyogrio

    df = pyogrio.read_dataframe(path, columns=[id_field, url_field])
    return df


def tiles_in_window(df, window, url_field: str, id_field: str):
    x0, y0, x1, y1 = window
    out = []
    for tid, url, geom in zip(df[id_field], df[url_field], df.geometry):
        bx0, by0, bx1, by1 = geom.bounds
        if bx1 >= x0 and bx0 <= x1 and by1 >= y0 and by0 <= y1:
            out.append((str(tid), str(url)))
    return out


def fetch(url: str, cache: pathlib.Path) -> pathlib.Path:
    cache.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(url.encode()).hexdigest()[:16] + "-" + url.rsplit("/", 1)[-1]
    p = cache / name
    if not p.exists():
        req = urllib.request.Request(url, headers={"User-Agent": "network-sims-scene-builder"})
        with urllib.request.urlopen(req, timeout=300) as r:
            data = r.read()
        p.with_suffix(".part").write_bytes(data)
        p.with_suffix(".part").rename(p)
    return p


def parse_obj(text: str):
    """Yield (vertices (n,3), faces (m,3) zero-based into those vertices) per object ('o' or 'g')."""
    verts: list[tuple[float, float, float]] = []
    objs: list[list[list[int]]] = []
    cur: list[list[int]] | None = None
    for line in text.splitlines():
        if line.startswith("v "):
            _, x, y, z = line.split()[:4]
            verts.append((float(x), float(y), float(z)))
        elif line.startswith(("o ", "g ")):
            cur = []
            objs.append(cur)
        elif line.startswith("f "):
            if cur is None:
                cur = []
                objs.append(cur)
            idx = [int(t.split("/")[0]) for t in line.split()[1:]]
            idx = [i - 1 if i > 0 else len(verts) + i for i in idx]
            for k in range(1, len(idx) - 1):  # fan triangulation
                cur.append([idx[0], idx[k], idx[k + 1]])
    V = np.asarray(verts, dtype=np.float64)
    for faces in objs:
        if not faces:
            continue
        F = np.asarray(faces, dtype=np.int64)
        used, inv = np.unique(F.ravel(), return_inverse=True)
        yield V[used], inv.reshape(-1, 3)


def write_ply(path: pathlib.Path, V: np.ndarray, F: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = (f"ply\nformat binary_little_endian 1.0\nelement vertex {len(V)}\n"
            "property float x\nproperty float y\nproperty float z\n"
            f"element face {len(F)}\nproperty list uchar int vertex_indices\nend_header\n")
    with open(path, "wb") as f:
        f.write(head.encode())
        f.write(V.astype("<f4").tobytes())
        rec = np.empty(len(F), dtype=[("n", "u1"), ("i", "<i4", 3)])
        rec["n"] = 3
        rec["i"] = F
        f.write(rec.tobytes())


SCENE_XML = """<scene version="2.1.0">
  <bsdf type="itu-radio-material" id="mat-{building_material}">
    <string name="type" value="{building_material}"/>
    <float name="thickness" value="{building_thickness}"/>
  </bsdf>
  <bsdf type="itu-radio-material" id="mat-{ground_material}">
    <string name="type" value="{ground_material}"/>
    <float name="thickness" value="10.0"/>
  </bsdf>
  <shape type="ply" id="mesh-ground">
    <string name="filename" value="meshes/ground.ply"/>
    <ref id="mat-{ground_material}" name="bsdf"/>
  </shape>
  <shape type="ply" id="mesh-buildings">
    <string name="filename" value="meshes/buildings.ply"/>
    <ref id="mat-{building_material}" name="bsdf"/>
  </shape>
</scene>
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="dataset YAML: tile_index, fields, obj member pattern per LoD")
    ap.add_argument("--window", required=True, help="x0,y0,x1,y1 in the dataset CRS (m)")
    ap.add_argument("--lod", default="12", help="LoD key in the config's obj_member map (e.g. 12, 13, 22)")
    ap.add_argument("--cache", default="cache")
    ap.add_argument("--out", required=True)
    ap.add_argument("--building-material", default="concrete")
    ap.add_argument("--ground-material", default="medium_dry_ground")
    a = ap.parse_args()

    cfg = yaml.safe_load(open(a.config))
    ti = pathlib.Path(cfg["tile_index"])
    if not ti.is_absolute() and not ti.exists():
        for base in (pathlib.Path(a.cache), pathlib.Path(a.config).parent):
            if (base / ti).exists():
                ti = base / ti
                break
    cfg["tile_index"] = str(ti)
    window = [float(v) for v in a.window.split(",")]
    x0, y0, x1, y1 = window
    df = read_tile_index(cfg["tile_index"], cfg["fields"]["obj_url"], cfg["fields"]["tile_id"])
    tiles = tiles_in_window(df, window, cfg["fields"]["obj_url"], cfg["fields"]["tile_id"])
    print(f"{len(tiles)} tiles intersect the window")
    member = cfg["obj_member"][a.lod]

    Vs, Fs, n_b, off = [], [], 0, 0
    for tid, url in tiles:
        z = zipfile.ZipFile(fetch(url, pathlib.Path(a.cache)))
        names = [n for n in z.namelist() if member in n and n.endswith(".obj")]
        for n in names:
            for V, F in parse_obj(z.read(n).decode("utf-8", "replace")):
                c = V[:, :2].mean(axis=0)
                if not (x0 <= c[0] <= x1 and y0 <= c[1] <= y1):
                    continue
                V = V.copy()
                V[:, 2] -= V[:, 2].min()          # building base on the ground plane
                V[:, 0] -= x0
                V[:, 1] -= y0
                Vs.append(V)
                Fs.append(F + off)
                off += len(V)
                n_b += 1
    if not Vs:
        raise SystemExit("no buildings in window")
    V, F = np.vstack(Vs), np.vstack(Fs)
    out = pathlib.Path(a.out)
    write_ply(out / "meshes" / "buildings.ply", V, F)
    w, h = x1 - x0, y1 - y0
    G = np.array([[0, 0, 0], [w, 0, 0], [w, h, 0], [0, h, 0]], dtype=np.float64)
    write_ply(out / "meshes" / "ground.ply", G, np.array([[0, 1, 2], [0, 2, 3]]))
    (out / "scene.xml").write_text(SCENE_XML.format(building_material=a.building_material, building_thickness=0.3,
                                                    ground_material=a.ground_material))
    meta = {"crs": cfg["crs"], "origin": [x0, y0], "window": window, "lod": a.lod, "buildings": n_b,
            "triangles": int(len(F)), "tiles": [t for t, _ in tiles], "dataset": cfg.get("name"),
            "version": cfg.get("version"), "terrain": "flat; buildings set on z=0 by their lowest vertex",
            "building_material": a.building_material, "ground_material": a.ground_material}
    (out / "scene.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps({k: meta[k] for k in ("buildings", "triangles", "lod")}))


if __name__ == "__main__":
    main()
