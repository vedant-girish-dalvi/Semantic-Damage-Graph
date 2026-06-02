from fastapi import FastAPI, Depends, HTTPException, UploadFile, File
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings
from neo4j import GraphDatabase
from functools import lru_cache
from typing import Annotated
from dotenv import load_dotenv
from datetime import date, timedelta
import os, json, random

# --- Load environment variables ---
load_dotenv()
uri  = os.getenv('uri')
user = os.getenv('user')
pwd  = os.getenv('pwd')


# --- Neo4j Driver Wrapper ---
class Neo4jConnection:
    def __init__(self, uri, user, pwd):
        self.driver = GraphDatabase.driver(uri, auth=(user, pwd))

    def close(self):
        self.driver.close()

    def query(self, query, parameters=None, db=None):
        with self.driver.session(database=db) if db else self.driver.session() as session:
            result = session.run(query, parameters)
            return [record.data() for record in result]


# --- Dependency injection ---
def get_db():
    db = Neo4jConnection(uri, user, pwd)
    try:
        yield db
    finally:
        db.close()


# --- Helper: generate N ascending random dates between 2023-01-01 and 2024-12-31 ---
def generate_ascending_dates(n: int) -> list[str]:
    start      = date(2023, 1, 1)
    end        = date(2024, 12, 31)
    total_days = (end - start).days

    offsets = sorted(random.sample(range(total_days + 1), n))
    return [(start + timedelta(days=o)).isoformat() for o in offsets]


# --- FastAPI Setup ---
app = FastAPI()


# --- Root / Health Check ---
@app.get("/")
async def root():
    return {"message": "FastAPI + Neo4j API is running!"}


# --- Upload JSON ---
@app.post("/upload_damage_json")
async def upload_damage_json(
    file: UploadFile = File(...),
    db: Annotated[Neo4jConnection, Depends(get_db)] = None
):
    if not file.filename.endswith(".json"):
        raise HTTPException(status_code=400, detail="Only JSON files are allowed")

    try:
        contents = await file.read()
        data = json.loads(contents.decode("utf-8"))

        created_nodes         = []
        created_relationships = []

        for damage_key, damage_obj in data.items():

            if "Metadata" not in damage_obj or "Timestamps" not in damage_obj:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid structure under '{damage_key}'. Required: Metadata + Timestamps."
                )

            metadata   = damage_obj["Metadata"]
            timestamps = damage_obj["Timestamps"]

            date_labels = generate_ascending_dates(len(timestamps))

            # ==========================================================
            # CREATE STRUCTURAL ELEMENT NODE
            # Extracted from Metadata: IFC_Element, IFC_GUID, IFC_Filepath
            # MERGE on IFC_GUID so the same physical element is never
            # duplicated even if multiple damage instances reference it.
            # ==========================================================
            ifc_element  = metadata.get("IFC_Element")
            ifc_guid     = metadata.get("IFC_GUID")
            ifc_filepath = metadata.get("IFC_Filepath")
            ifc_data     = metadata.get("IFC_Data")

            structural_element_query = """
            MERGE (se:StructuralElement {IFC_GUID: $IFC_GUID})
            SET se.name         = $IFC_Element,
                se.IFC_Element  = $IFC_Element,
                se.IFC_Filepath = $IFC_Filepath,
                se.IFC_Data     = $IFC_Data
            RETURN se
            """

            structural_element_params = {
                "IFC_GUID":     ifc_guid,
                "IFC_Element":  ifc_element,
                "IFC_Filepath": ifc_filepath,
                "IFC_Data":     ifc_data,
            }

            se_result = db.query(structural_element_query, structural_element_params)
            created_nodes.append(se_result)

            # ==========================================================
            # CREATE DAMAGE NODE
            # IFC fields removed — they now live on StructuralElement.
            # ==========================================================
            damage_id = metadata.get("Damage_ID", damage_key)

            damage_query = """
            MERGE (d:Damage {Damage_ID: $Damage_ID})
            SET d.name           = $Damage_ID,
                d.DamageKey      = $DamageKey,
                d.DamageType     = $DamageType,
                d.Image_Filename = $Image_Filename,
                d.Storage_Path   = $Storage_Path
            RETURN d
            """

            damage_params = {
                "Damage_ID":      damage_id,
                "DamageKey":      damage_key,
                "DamageType":     metadata.get("DamageType"),
                "Image_Filename": metadata.get("Image_Filename"),
                "Storage_Path":   metadata.get("Storage_Path"),
            }

            damage_result = db.query(damage_query, damage_params)
            created_nodes.append(damage_result)

            # ==========================================================
            # RELATIONSHIP: Damage -[:BELONGS_TO]-> StructuralElement
            # Connects the crack instance to the physical IFC element
            # it was detected on.
            # ==========================================================
            belongs_to_query = """
            MATCH (d:Damage            {Damage_ID: $Damage_ID}),
                  (se:StructuralElement {IFC_GUID:  $IFC_GUID})
            MERGE (d)-[:BELONGS_TO]->(se)
            """
            db.query(belongs_to_query, {
                "Damage_ID": damage_id,
                "IFC_GUID":  ifc_guid,
            })
            created_relationships.append({
                "from": damage_id,
                "to":   ifc_guid,
                "type": "BELONGS_TO",
            })

            # ==========================================================
            # CREATE TIMESTAMP NODES
            # ==========================================================
            prev_timestamp_id = None

            for idx, ts in enumerate(timestamps):
                timestamp_num  = ts.get("Timestamp")
                timestamp_date = date_labels[idx]
                timestamp_id   = f"{damage_id}_timestamp_{timestamp_num}"

                timestamp_query = """
                CREATE (t:Timestamp {
                    Timestamp_id:           $Timestamp_id,
                    name:                   $name,
                    Timestamp:              $Timestamp,
                    crackLength_mm:         $crackLength_mm,
                    crackWidth_mm:          $crackWidth_mm,
                    crackOrientation:       $crackOrientation,
                    Max_Width_3D_Position:  $Max_Width_3D_Position
                })
                RETURN t
                """

                timestamp_params = {
                    "Timestamp_id":          timestamp_id,
                    "name":                  timestamp_date,
                    "Timestamp":             timestamp_date,
                    "crackLength_mm":        ts.get("crackLength_mm"),
                    "crackWidth_mm":         ts.get("crackWidth_mm"),
                    "crackOrientation":      json.dumps(ts.get("crackOrientation")),
                    "Max_Width_3D_Position": json.dumps(ts.get("Max_Width_3D_Position")),
                }

                timestamp_result = db.query(timestamp_query, timestamp_params)
                created_nodes.append(timestamp_result)

                # --- Relationship: Damage -[:HAS_TIMESTAMP]-> Timestamp ---
                rel_query = """
                MATCH (d:Damage    {Damage_ID:    $Damage_ID}),
                      (t:Timestamp {Timestamp_id: $Timestamp_id})
                MERGE (d)-[:HAS_TIMESTAMP]->(t)
                """
                db.query(rel_query, {
                    "Damage_ID":    damage_id,
                    "Timestamp_id": timestamp_id,
                })
                created_relationships.append({
                    "from": damage_id,
                    "to":   timestamp_id,
                    "type": "HAS_TIMESTAMP",
                })

                # --- Relationship: Timestamp -[:NEXT_TIMESTAMP]-> Timestamp ---
                if prev_timestamp_id:
                    next_rel_query = """
                    MATCH (t1:Timestamp {Timestamp_id: $t1}),
                          (t2:Timestamp {Timestamp_id: $t2})
                    MERGE (t1)-[:NEXT_TIMESTAMP]->(t2)
                    """
                    db.query(next_rel_query, {
                        "t1": prev_timestamp_id,
                        "t2": timestamp_id,
                    })
                    created_relationships.append({
                        "from": prev_timestamp_id,
                        "to":   timestamp_id,
                        "type": "NEXT_TIMESTAMP",
                    })

                prev_timestamp_id = timestamp_id

        return {
            "status":                "success",
            "damage_nodes_created":  len([n for n in created_nodes if n]),
            "relationships_created": len(created_relationships),
        }

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON format")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))