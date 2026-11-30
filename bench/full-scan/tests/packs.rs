//! The repo's interval-store fixtures (`site/functions/_lib/fixtures/iv/interval-store/g*`) as slim packs, the way
//! `fsb pack-slim` writes them (load, `SlimIndex::from_index`, write), each pinned by a digest of its bytes
//! (`tests/golden/slim-packs.json`; the header's one timing, `stats.build_s`, left out). The digests are the loader's
//! from before class columns came from the store (`classes.rs`; it knew `c2`..`c4` and gcs's names for them), taken in
//! CI on the commit that added this test. Each fixture as committed (class columns `c2`..`c4`, read off the store or
//! named by `-C`; on gcs's branch, its own names with its `-C`) and as a copy under gcs's names with gcs's `-C`
//! (`2=nearline_bytes,3=coldline_bytes,4=archive_bytes`, what `dt-cloud vm-pack build` passes there) gives exactly
//! those bytes: gcs's slots, their order and its packs are unchanged. Re-pinned, deliberately, for pack format 2 (the
//! ages: the header's version, `mtime`, `last_read` and the directories' read days, `slim.rs`), with the tenth fixture
//! (`g10`, `fixtures/iv/gen.py`): every pack's bytes moved there, and each pair of fixtures that held the same pack still
//! does (`g1`, `g3`, `g4`, `g6`; `g2`, `g5`). The eleventh (`g11`: owners × classes, specs/vm-mode.md §7.2) pinned
//! beside them, the others' unchanged. Re-pinned for the objects a store keeps only in a directory's row (`load`'s
//! `residuals`, specs/vm-mode.md §6.1): the packs of the fixtures holding such rows moved (`g2`, `g5`: `bk/m/twin`'s
//! object; `g1`, `g3`, `g4`, `g6`: directory rows of theirs that don't add up), still one pack per pair; the others'
//! are unchanged.

use std::collections::BTreeMap;
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::RecordBatch;
use arrow_schema::{Field, Schema};
use full_scan::classes;
use full_scan::load::load;
use full_scan::slim::SlimIndex;
use full_scan::store;
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use parquet::arrow::ArrowWriter;
use serde_json::Value;
use sha2::{Digest, Sha256};

const GCS_NAMES: [(&str, &str); 3] = [("c2", "nearline_bytes"), ("c3", "coldline_bytes"), ("c4", "archive_bytes")];
/// gcs's `-C` (its `interval_store.CLASS_COLS`).
const GCS: &str = "2=nearline_bytes,3=coldline_bytes,4=archive_bytes";

fn fixtures() -> Vec<PathBuf> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/iv/interval-store");
    let mut v: Vec<PathBuf> = std::fs::read_dir(&dir).unwrap().map(|e| e.unwrap().path()).filter(|p| p.is_dir()).collect();
    v.sort();
    assert_eq!(v.len(), 11, "{}: the eleven fixture generations", dir.display());
    v
}

/// The fixtures' class columns. Each branch cuts them under its own: cloud's `c2`..`c4` (what the pins are of), gcs's
/// names for the same classes (the same data, read with gcs's `-C`), or another deployment's (hf: `private_bytes`,
/// `git_bytes`: other classes, where the pins don't apply; the tests say so and pass).
#[derive(Clone, Copy, PartialEq)]
enum Fixtures {
    Cloud,
    Gcs,
    Other,
}

fn fixture_columns(fx: &[PathBuf]) -> Fixtures {
    let p = fx[0].join("served/path.parquet");
    let b = ParquetRecordBatchReaderBuilder::try_new(File::open(&p).unwrap()).unwrap();
    let names: Vec<String> = b.schema().fields().iter().map(|f| f.name().clone()).collect();
    let has = |cols: [&str; 3]| cols.iter().all(|c| names.iter().any(|n| n == c));
    if has(GCS_NAMES.map(|(c, _)| c)) {
        Fixtures::Cloud
    } else if has(GCS_NAMES.map(|(_, g)| g)) {
        Fixtures::Gcs
    } else {
        eprintln!("{}: neither cloud's nor gcs's class columns ({names:?}); the pinned packs are of those", p.display());
        Fixtures::Other
    }
}

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// `src` copied to `dst`, every `path.parquet` rewritten with its columns renamed (`ren`), row group by row group.
fn renamed_copy(src: &Path, dst: &Path, ren: &[(&str, &str)]) {
    std::fs::create_dir_all(dst).unwrap();
    for e in std::fs::read_dir(src).unwrap() {
        let p = e.unwrap().path();
        let to = dst.join(p.file_name().unwrap());
        if p.is_dir() {
            renamed_copy(&p, &to, ren);
        } else if p.file_name().unwrap() == "path.parquet" {
            rename_columns(&p, &to, ren);
        } else {
            std::fs::copy(&p, &to).unwrap();
        }
    }
}

fn rename_columns(src: &Path, dst: &Path, ren: &[(&str, &str)]) {
    let b = ParquetRecordBatchReaderBuilder::try_new(File::open(src).unwrap()).unwrap();
    let groups = b.metadata().num_row_groups();
    let fields: Vec<Field> = b
        .schema()
        .fields()
        .iter()
        .map(|f| {
            let name = ren.iter().find(|(a, _)| *a == f.name().as_str()).map_or(f.name().as_str(), |(_, b)| *b);
            f.as_ref().clone().with_name(name)
        })
        .collect();
    let schema = Arc::new(Schema::new(fields));
    let mut w = ArrowWriter::try_new(File::create(dst).unwrap(), schema.clone(), None).unwrap();
    for g in 0..groups {
        let r = ParquetRecordBatchReaderBuilder::try_new(File::open(src).unwrap()).unwrap().with_row_groups(vec![g]).build().unwrap();
        for batch in r {
            w.write(&RecordBatch::try_new(schema.clone(), batch.unwrap().columns().to_vec()).unwrap()).unwrap();
        }
        w.flush().unwrap();
    }
    w.close().unwrap();
}

/// A pack's bytes, digested: the magic, the header (less `meta.stats.build_s`, a timing) and every section.
fn digest(pack: &Path) -> String {
    let b = std::fs::read(pack).unwrap();
    let hl = u64::from_le_bytes(b[8..16].try_into().unwrap()) as usize;
    let mut h: Value = serde_json::from_slice(&b[16..16 + hl]).unwrap();
    let first = h["sections"].as_array().unwrap().iter().map(|s| s["offset"].as_u64().unwrap()).min().unwrap() as usize;
    h["meta"]["stats"].as_object_mut().unwrap().remove("build_s").expect("the build's time");
    let mut d = Sha256::new();
    d.update(&b[..8]);
    d.update(serde_json::to_vec(&h).unwrap());
    d.update(&b[first..]);
    hex::encode(d.finalize())
}

/// `gen`'s slim pack (`-C`: `named`), written to `out`: its digest.
fn slim_pack(gen: &Path, named: Option<&str>, out: &Path) -> String {
    let cs = named.map(|s| classes::parse(s).unwrap());
    let idx = load(&store::open(gen).unwrap(), cs.as_deref()).unwrap();
    SlimIndex::from_index(&idx).unwrap().write(out).unwrap();
    digest(out)
}

#[test]
fn fixture_slim_packs() {
    let fx = fixtures();
    let kind = fixture_columns(&fx);
    if kind == Fixtures::Other {
        return;
    }
    let tmp = scratch("fixture-slim-packs");
    let mut got: BTreeMap<String, String> = BTreeMap::new();
    for g in fx {
        let n = g.file_name().unwrap().to_string_lossy().into_owned();
        let plain = slim_pack(&g, (kind == Fixtures::Gcs).then_some(GCS), &tmp.join(format!("{n}.fsb")));
        if kind == Fixtures::Cloud {
            assert_eq!(slim_pack(&g, Some("2=c2,3=c3,4=c4"), &tmp.join(format!("{n}-named.fsb"))), plain, "{n}: its class columns named");
        }
        let gcs = tmp.join(format!("{n}-gcs"));
        renamed_copy(&g, &gcs, &GCS_NAMES);
        assert_eq!(slim_pack(&gcs, Some(GCS), &tmp.join(format!("{n}-gcs.fsb"))), plain, "{n}: under gcs's class column names");
        got.insert(n, plain);
    }
    let golden = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/golden/slim-packs.json");
    let want: BTreeMap<String, String> = match std::fs::read(&golden) {
        Ok(b) => serde_json::from_slice(&b).unwrap(),
        Err(_) => panic!("{} missing; this tree's digests:\n{}", golden.display(), serde_json::to_string_pretty(&got).unwrap()),
    };
    assert_eq!(got, want);
}

/// A store in gcs's names without its `-C`: the columns have no class ids, and the load says so (it never drops them).
#[test]
fn gcs_names_need_their_classes_named() {
    let fx = fixtures();
    if fixture_columns(&fx) == Fixtures::Other {
        return;
    }
    let tmp = scratch("gcs-unnamed");
    renamed_copy(&fx[0], &tmp.join("g"), &GCS_NAMES);
    let e = load(&store::open(&tmp.join("g")).unwrap(), None).err().unwrap().to_string();
    assert_eq!(
        e,
        format!(
            "{}: class column `nearline_bytes` has no class id: name the store's class columns (`-C K=COLUMN,…`)",
            tmp.join("g/served/path.parquet").display()
        )
    );
}
