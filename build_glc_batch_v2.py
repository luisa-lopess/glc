#!/usr/bin/env python3
"""ActTrust TXT -> GLC datasets JSON builder v2.

Creates one dataset per PARTICIPANT_DC# and separate raw/clean file records.
Ignores SUBJECT_NAME. Resolves devices against devices.json by serial/model.
Never edits source TXT files and never overwrites the base JSON by default.

Example:
python3 build_glc_batch_v2.py --input-dir data/recordings \
  --base-json data/datasets.json --devices-json data/devices.json \
  --participants-csv data/participants.csv --recursive \
  --recordings-root data/recordings \
  --output data/datasets_v2_generated.json \
  --audit data/glc_batch_v2_audit.json
"""
from __future__ import annotations
import argparse, copy, csv, json, re, sys, hashlib
from collections import defaultdict
from pathlib import Path

EXPECTED = ["DATE","TIME","MS","EVENT","TEMPERATURE","EXT TEMPERATURE",
"ORIENTATION","PIM","PIMn","TAT","TATn","ZCM","ZCMn","LIGHT","AMB LIGHT",
"RED LIGHT","GREEN LIGHT","BLUE LIGHT","IR LIGHT","UVA LIGHT","UVB LIGHT","STATE"]
NAME_RE = re.compile(r"^(?P<pid>[A-Za-z0-9-]+)_(?P<wave>DC\d+)_(?P<state>raw|clean)\.txt$", re.I)

def norm(s):
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())

def load_json(path):
    try: return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as e: raise SystemExit(f"ERROR reading {path}: {e}")

def decode(path):
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try: return raw.decode(enc), ("UTF-8" if enc.startswith("utf-8") else "ISO-8859-1")
        except UnicodeDecodeError: pass
    raise ValueError("Could not decode file as UTF-8 or Latin-1")

def header_candidate(line):
    candidates=[]
    for delim,label in [("\t","tab"),(";","semicolon"),(",","comma")]:
        try:
            fields=next(csv.reader([line], delimiter=delim, skipinitialspace=True))
        except Exception:
            fields=line.split(delim)
        fields=[x.strip().strip('"').strip() for x in fields]
        normalized=[norm(x) for x in fields]
        expected=[norm(x) for x in EXPECTED]
        score=sum(a==b for a,b in zip(normalized,expected))
        # Permit harmless extra columns or a BOM while requiring all canonical names in order.
        full=(len(fields)>=len(EXPECTED) and normalized[:len(expected)]==expected)
        candidates.append((len(EXPECTED) if full else score,len(fields),delim,label,fields))
    return max(candidates,key=lambda x:(x[0],x[1]))

def parse_metadata(lines):
    result={}
    for line in lines:
        m=re.match(r"^\s*([^:]+?)\s*:\s*(.*?)\s*$",line)
        if not m: continue
        key=re.sub(r"[^A-Z0-9]","_",m.group(1).strip().upper()).strip("_")
        if key and key!="SUBJECT_NAME": result[key]=m.group(2).strip()
    return result

def meta_value(meta,*aliases):
    normalized={norm(k):v for k,v in meta.items()}
    for alias in aliases:
        value=normalized.get(norm(alias))
        if value not in (None,""): return value
    return ""

def serial_key(value):
    """Normalize numeric serials without losing the original inventory value."""
    raw = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    if not raw:
        return ""
    # Serial numbers such as 774 and 0774 are equivalent; keep alphanumeric IDs intact.
    if raw.isdigit():
        return raw.lstrip("0") or "0"
    return raw

def model_key(value):
    value = norm(value)
    if "ACTTRUST2" in value or value in {"AT2", "ACT2"}:
        return "ACTTRUST2"
    if "ACTTRUST1" in value or value in {"AT1", "ACT1"}:
        return "ACTTRUST1"
    return value

def load_devices(path):
    rows=load_json(path)
    if not isinstance(rows,list): raise SystemExit("devices.json must be a JSON list.")
    index=defaultdict(list)
    ids=set()
    for d in rows:
        if not isinstance(d,dict):
            continue
        serial=serial_key(d.get("device_serial_number", ""))
        if serial: index[serial].append(d)
        internal_id=d.get("device_internal_id")
        if internal_id:
            if internal_id in ids:
                raise SystemExit(f"Duplicate device_internal_id in devices.json: {internal_id}")
            ids.add(internal_id)
    return index, rows

def resolve_device(meta,index):
    serial_raw=meta_value(meta,"DEVICE_ID","DEVICE ID","DEVICE_SERIAL","DEVICE_SERIAL_NUMBER",
                          "SERIAL_NUMBER","SERIAL NUMBER","SERIAL")
    model_raw=meta_value(meta,"DEVICE_MODEL","DEVICE MODEL","MODEL")
    serial=serial_key(serial_raw)
    model=model_key(model_raw)
    candidates=index.get(serial,[]) if serial else []
    if not candidates:
        return None,{"device_serial_from_txt":serial_raw,"device_model_from_txt":model_raw,
                     "device_resolution":"serial_not_found_or_missing"}
    # Model is required to disambiguate numeric serials across device generations.
    matches=[d for d in candidates if not model or model_key(d.get("device_model", ""))==model]
    if len(matches)==1:
        return matches[0].get("device_internal_id"),{
            "device_serial_from_txt":serial_raw,"device_model_from_txt":model_raw,
            "device_resolution":"matched" if str(matches[0].get("device_serial_number", ""))==str(serial_raw).strip() else "matched_normalized_serial",
            "device_serial_inventory":matches[0].get("device_serial_number", "")}
    return None,{"device_serial_from_txt":serial_raw,"device_model_from_txt":model_raw,
                 "device_resolution":"ambiguous_multiple_inventory_matches" if matches else "model_mismatch",
                 "device_serial_inventory_candidates":";".join(str(d.get("device_internal_id", "")) for d in candidates)}

def inspect_txt(path,device_index):
    text,encoding=decode(path); lines=text.splitlines(); found=None
    for i,line in enumerate(lines):
        score,n,delim,label,fields=header_candidate(line)
        if n>=len(EXPECTED) and score==len(EXPECTED):
            found=(i,delim,label,fields[:len(EXPECTED)]); break
    if found is None:
        raise ValueError(f"Expected the {len(EXPECTED)}-column DATE...STATE header was not found.")
    idx,delim,label,columns=found
    metadata=parse_metadata(lines[:idx])
    data=[x for x in lines[idx+1:] if x.strip()]
    bad=[]
    for line_no,line in enumerate(data,start=idx+2):
        try:
            width=len(next(csv.reader([line], delimiter=delim, skipinitialspace=True)))
        except Exception:
            width=-1
        if width!=len(columns):
            bad.append({"line":line_no,"observed_columns":width})
            if len(bad)>=10: break
    raw_interval=meta_value(metadata,"INTERVAL","SAMPLING_INTERVAL","SAMPLE_INTERVAL")
    try: interval=int(float(raw_interval.replace(",","."))) if raw_interval else 60
    except ValueError: interval=None
    device_id,device_audit=resolve_device(metadata,device_index)
    return {"header_row":idx+1,"delimiter":label,"encoding":encoding,"columns":columns,
            "data_rows":len(data),"bad_width_rows_sample":bad,"sampling_interval":interval,
            "device_id":device_id,**device_audit}

def load_participants(path):
    if not path: return None
    known=set()
    with Path(path).open(encoding="utf-8-sig",newline="") as f:
        reader=csv.DictReader(f)
        if not reader.fieldnames or "participant_internal_id" not in reader.fieldnames:
            raise SystemExit("participants.csv must contain participant_internal_id.")
        for row in reader:
            pid=(row.get("participant_internal_id") or "").strip()
            if pid: known.add(pid)
    return known

def file_template(dataset,state):
    wanted="raw" if state=="raw" else "processed"
    files=dataset.get("dataset_file",[])
    return next((x for x in files if x.get("dataset_file_data_state")==wanted),
                files[0] if files else None)

def make_file_record(template,dataset_id,state,info,root):
    rec=copy.deepcopy(template)
    suffix="raw" if state=="raw" else "clean"
    rec["dataset_file_names"]=[f"{root.rstrip('/')}/{dataset_id}/{dataset_id}_{suffix}.txt"]
    rec["dataset_file_format"]="txt"
    rec["dataset_file_encoding"]=[info["encoding"]]
    rec["dataset_file_header_row"]=info["header_row"]
    rec["dataset_file_data_state"]="raw" if state=="raw" else "processed"
    temporal=rec.setdefault("dataset_file_temporal_resolution",{})
    if isinstance(temporal,dict) and info["sampling_interval"] is not None:
        temporal["value"]=info["sampling_interval"]
    # Avoid copying a donor device ID when this file cannot be matched.
    if info["device_id"]: rec["dataset_file_crossref_device_id"]=info["device_id"]
    else: rec.pop("dataset_file_crossref_device_id",None)
    return rec

def main():
    ap=argparse.ArgumentParser(description="Build and audit GLC dataset JSON from ActTrust TXT files.")
    ap.add_argument("--input-dir",required=True)
    ap.add_argument("--base-json",required=True,help="GLC datasets JSON list, not a .glc-template.json.")
    ap.add_argument("--devices-json",required=True)
    ap.add_argument("--participants-csv")
    ap.add_argument("--output",default="datasets_v2_generated.json")
    ap.add_argument("--audit",default="glc_batch_v2_audit.json")
    ap.add_argument("--warnings-log",default="glc_batch_v2_warnings.csv",
                    help="CSV listing every file with warnings and the warning details.")
    ap.add_argument("--incomplete-log",default="glc_batch_v2_incomplete_datasets.csv",
                    help="CSV listing each dataset missing raw or clean.")
    ap.add_argument("--recursive",action="store_true")
    ap.add_argument("--exclude-dir",action="append",default=["non_wear_copy"], help="Directory name to exclude; repeat to add more. Default excludes the duplicate staging folder non_wear_copy.")
    ap.add_argument("--device-audit",default="glc_batch_v2_device_audit.csv",help="CSV device usage and inventory audit.")
    ap.add_argument("--recordings-root",default="data/recordings")
    ap.add_argument("--strict",action="store_true",help="Exit with code 2 if any warnings/issues exist.")
    a=ap.parse_args()
    root=Path(a.input_dir).expanduser().resolve()
    base_path=Path(a.base_json).expanduser().resolve()
    devices_path=Path(a.devices_json).expanduser().resolve()
    for p in (root,base_path,devices_path):
        if not p.exists(): raise SystemExit(f"ERROR: path does not exist: {p}")
    if not root.is_dir(): raise SystemExit("--input-dir must be a directory.")
    base=load_json(base_path)
    if not isinstance(base,list): raise SystemExit("--base-json must be a JSON list, not a Builder template object.")
    if base and not all(isinstance(x,dict) and x.get("dataset_internal_id") for x in base):
        raise SystemExit("Base JSON entries must contain dataset_internal_id.")
    device_index,device_inventory=load_devices(devices_path)
    participants=load_participants(a.participants_csv)
    paths=sorted(p for p in (root.rglob("*") if a.recursive else root.iterdir())
                 if p.is_file() and p.suffix.lower()==".txt"
                 and not any(part.lower() in {x.lower() for x in a.exclude_dir} for part in p.relative_to(root).parts[:-1]))
    if not paths: raise SystemExit(f"No TXT files found in {root}")

    found=defaultdict(dict); file_audit=[]; skipped=[]; duplicates=[]
    print(f"Inspecting {len(paths)} TXT files...")
    for n,path in enumerate(paths,1):
        print(f"[{n}/{len(paths)}] {path.name}",flush=True)
        m=NAME_RE.match(path.name)
        if not m:
            skipped.append({"file":str(path),"reason":"filename_not_matching_expected_pattern"}); continue
        pid=m.group("pid").upper(); wave=m.group("wave").upper()
        state=m.group("state").lower(); did=f"{pid}_{wave}"
        if state in found[did]:
            duplicates.append({"dataset_id":did,"state":state,"file":str(path)}); continue
        try:
            info=inspect_txt(path,device_index)
            found[did][state]=info
            issues=[]
            if info["device_resolution"] not in ("matched", "matched_normalized_serial"): issues.append("device_"+info["device_resolution"])
            if info["bad_width_rows_sample"]: issues.append("inconsistent_row_width")
            if participants is not None and pid not in participants: issues.append("participant_not_in_participants_csv")
            file_audit.append({"file":str(path),"status":"WARNING" if issues else "OK",
                "dataset_id":did,"participant_id":pid,"state":state,
                "header_row":info["header_row"],"delimiter":info["delimiter"],
                "encoding":info["encoding"],"data_rows":info["data_rows"],
                "sampling_interval":info["sampling_interval"],"device_id_resolved":info["device_id"],
                "device_serial_from_txt":info["device_serial_from_txt"],
                "device_model_from_txt":info["device_model_from_txt"],
                "device_resolution":info["device_resolution"],
                "bad_width_rows_sample":info["bad_width_rows_sample"],"issues":issues})
        except Exception as e:
            file_audit.append({"file":str(path),"status":"ERROR","error":str(e)})

    existing={x["dataset_internal_id"]:x for x in base}
    generated=[]; dataset_audit=[]
    for did in sorted(found):
        states=found[did]; pid,wave=did.rsplit("_",1)
        donor=existing.get(did) or next(
            (x for x in base if str(x.get("dataset_internal_id","")).endswith("_"+wave)),
            base[0] if base else None)
        if donor is None:
            dataset_audit.append({"dataset_id":did,"status":"ERROR","issues":["no_template_dataset_available"]})
            continue
        record=copy.deepcopy(donor)
        record["dataset_internal_id"]=did
        record["dataset_participant_associated"]=True
        record.setdefault("dataset_crossref",{})["dataset_crossref_participant_id"]=pid
        record["dataset_file"]=[]
        for state in ("raw","clean"):
            if state not in states: continue
            template=file_template(donor,state) or file_template(donor,"raw")
            if template:
                record["dataset_file"].append(make_file_record(template,did,state,states[state],a.recordings_root))
        issues=[]
        if set(states)!={"raw","clean"}: issues.append("incomplete_raw_clean_pair")
        if participants is not None and pid not in participants: issues.append("participant_not_in_participants_csv")
        for state,info in states.items():
            if info["device_resolution"] not in ("matched", "matched_normalized_serial"): issues.append(f"{state}_device_{info['device_resolution']}")
            if info["bad_width_rows_sample"]: issues.append(f"{state}_inconsistent_row_width")
        dataset_audit.append({"dataset_id":did,"participant_id":pid,"wave":wave,
            "files_found":sorted(states),"status":"WARNING" if issues else "OK",
            "issues":sorted(set(issues))})
        generated.append(record)

    # Keep records in the base JSON that were not encountered in this input batch.
    for record in base:
        if record["dataset_internal_id"] not in found: generated.append(copy.deepcopy(record))
    generated.sort(key=lambda x:x.get("dataset_internal_id",""))

    ids=[x.get("dataset_internal_id") for x in generated]
    duplicate_ids=sorted({x for x in ids if ids.count(x)>1})
    json_paths=[]
    for d in generated:
        for f in d.get("dataset_file",[]): json_paths.extend(f.get("dataset_file_names",[]))
    duplicate_paths=sorted({x for x in json_paths if json_paths.count(x)>1})
    errors=[x for x in file_audit if x["status"]=="ERROR"]
    warnings=[x for x in file_audit if x["status"]=="WARNING"]
    complete=sum(set(x.get("files_found",[]))=={"raw","clean"} for x in dataset_audit)
    incomplete_details=[]
    for item in dataset_audit:
        states=set(item.get("files_found",[]))
        if states != {"raw","clean"}:
            missing=[state for state in ("raw","clean") if state not in states]
            incomplete_details.append({
                "dataset_id":item["dataset_id"],
                "participant_id":item.get("participant_id",""),
                "wave":item.get("wave",""),
                "files_found":";".join(sorted(states)),
                "missing_file":";".join(missing),
                "status":item.get("status",""),
                "other_issues":";".join(x for x in item.get("issues",[]) if x!="incomplete_raw_clean_pair")
            })
    incomplete=len(incomplete_details)
    warning_details=[]
    for item in warnings:
        warning_details.append({
            "file":item.get("file",""),
            "dataset_id":item.get("dataset_id",""),
            "participant_id":item.get("participant_id",""),
            "state":item.get("state",""),
            "warnings":";".join(item.get("issues",[])),
            "device_serial_from_txt":item.get("device_serial_from_txt",""),
            "device_model_from_txt":item.get("device_model_from_txt",""),
            "device_resolution":item.get("device_resolution",""),
            "device_serial_inventory":item.get("device_serial_inventory", ""),
            "bad_width_rows_sample":json.dumps(item.get("bad_width_rows_sample",[]),ensure_ascii=False)
        })
    # Device-level audit: inventory completeness, matching usage, and unresolved serials.
    usage=defaultdict(list)
    for item in file_audit:
        if item.get("device_id_resolved"):
            usage[item["device_id_resolved"]].append(item.get("file", ""))
    device_audit_rows=[]
    for device in device_inventory:
        did=device.get("device_internal_id", "")
        device_audit_rows.append({
            "device_internal_id":did,
            "device_model":device.get("device_model", ""),
            "device_serial_number":device.get("device_serial_number", ""),
            "files_matched":len(usage.get(did, [])),
            "matched_files":";".join(usage.get(did, [])),
            "inventory_status":"used_in_recordings" if usage.get(did) else "not_observed_in_scanned_files",
            "calibration_date":device.get("device_calibration_date", ""),
            "datasheet_id":device.get("device_datasheet_id", ""),
            "sensor_count":len(device.get("device_sensors", [])) if isinstance(device.get("device_sensors"), list) else ""
        })
    unresolved_serials=defaultdict(list)
    for item in warnings:
        if item.get("device_resolution")!="matched" and item.get("device_resolution")!="matched_normalized_serial":
            key=(item.get("device_model_from_txt", ""),item.get("device_serial_from_txt", ""),item.get("device_resolution", ""))
            unresolved_serials[key].append(item.get("file", ""))
    device_summary={
        "inventory_device_count":len(device_inventory),
        "devices_used_in_scanned_recordings":sum(bool(usage.get(d.get("device_internal_id", ""))) for d in device_inventory),
        "files_with_resolved_device":sum(bool(x.get("device_id_resolved")) for x in file_audit),
        "files_with_unresolved_device":sum(bool(x.get("device_resolution") not in ("matched", "matched_normalized_serial")) for x in file_audit if "device_resolution" in x),
        "unresolved_serial_groups":[{"model":k[0],"serial":k[1],"reason":k[2],"file_count":len(v),"files":v} for k,v in sorted(unresolved_serials.items())]
    }

    audit={"script_version":"2.1","input_directory":str(root),"base_json":str(base_path),
        "devices_json":str(devices_path),"files_discovered":len(paths),
        "files_recognized":sum(len(x) for x in found.values()),"files_with_errors":len(errors),
        "files_with_warnings":len(warnings),"files_skipped_filename":skipped,
        "duplicate_files":duplicates,"datasets_discovered":len(found),
        "datasets_complete_raw_clean":complete,"datasets_incomplete":incomplete,
        "unknown_participants":sorted({x["participant_id"] for x in dataset_audit
            if "participant_not_in_participants_csv" in x["issues"]}),
        "duplicate_dataset_ids_in_output":duplicate_ids,
        "duplicate_file_paths_in_output":duplicate_paths,
        "file_audit":file_audit,"dataset_audit":dataset_audit,
        "warnings_detail":warning_details,"incomplete_dataset_details":incomplete_details,"device_audit":device_summary,"device_inventory_audit":device_audit_rows}

    out=Path(a.output).expanduser().resolve(); audit_path=Path(a.audit).expanduser().resolve()
    warnings_path=Path(a.warnings_log).expanduser().resolve()
    incomplete_path=Path(a.incomplete_log).expanduser().resolve()
    device_audit_path=Path(a.device_audit).expanduser().resolve()
    for target in (out,audit_path,warnings_path,incomplete_path,device_audit_path): target.parent.mkdir(parents=True,exist_ok=True)
    out.write_text(json.dumps(generated,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    audit_path.write_text(json.dumps(audit,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    warning_fields=["file","dataset_id","participant_id","state","warnings",
                    "device_serial_from_txt","device_model_from_txt","device_resolution","device_serial_inventory","bad_width_rows_sample"]
    with warnings_path.open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=warning_fields); writer.writeheader(); writer.writerows(warning_details)
    incomplete_fields=["dataset_id","participant_id","wave","files_found","missing_file","status","other_issues"]
    with incomplete_path.open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=incomplete_fields); writer.writeheader(); writer.writerows(incomplete_details)
    device_fields=["device_internal_id","device_model","device_serial_number","files_matched","matched_files","inventory_status","calibration_date","datasheet_id","sensor_count"]
    with device_audit_path.open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=device_fields); writer.writeheader(); writer.writerows(device_audit_rows)
    print("\n"+"="*58+"\nGLC BATCH BUILDER V2 — SUMMARY\n"+"="*58)
    print(f"TXT discovered              : {len(paths)}")
    print(f"Files recognized            : {audit['files_recognized']}")
    print(f"Parser errors                : {len(errors)}")
    print(f"Files with warnings          : {len(warnings)}")
    print(f"Files skipped                : {len(skipped)}")
    print(f"Duplicate files              : {len(duplicates)}")
    print(f"Datasets discovered          : {len(found)}")
    print(f"Complete raw + clean         : {complete}")
    print(f"Incomplete datasets          : {incomplete}")
    print(f"Duplicate dataset IDs        : {len(duplicate_ids)}")
    print(f"Duplicate JSON file paths    : {len(duplicate_paths)}")
    print(f"\nGenerated JSON: {out}\nAudit report  : {audit_path}\nWarnings CSV  : {warnings_path}\nIncomplete CSV: {incomplete_path}\nDevice audit  : {device_audit_path}")
    has_issues=bool(errors or warnings or skipped or duplicates or duplicate_ids or duplicate_paths)
    print("\nRESULT: REVIEW REQUIRED" if has_issues else "\nRESULT: checks passed")
    return 2 if a.strict and has_issues else 0

if __name__=="__main__":
    sys.exit(main())
