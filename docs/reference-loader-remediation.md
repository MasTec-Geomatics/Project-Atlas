# Reference loader failure investigation

The three rotated API logs contained 104,573 valid JSON records from December 4–9,
2026 (UTC). They cover development runs and include unrelated test traffic.
There were 93 distinct `load_failed` events. All were for Texas. Numeric run IDs
were reused across database instances, so the table associates them with the
layer and state. The five `background_load_failed` events are batch summaries.
Four list all submitted layers and one lists the failed layers. Startup
reconciliation also marked two interrupted runs failed in one aggregate event
without layer, state, or run ID.

The 118 cancellations are separate from the failure count. For 111 queued runs,
`load_canceled` and `load_skipped` recorded the request and its acknowledgement.
The other seven had started when they were canceled. Each `load_failed` event
has a unique layer, state, and run ID combination.

Five starts have no matching terminal event in these files.
`environment.critical_habitat_proposed` TX 86, `land.rrc_base_air_l` TX 40,
`boundaries.states` AK 43, `hydro.flowlines` TX 267, and `hydro.waterbodies`
TX 269 have unknown outcomes within the log window.

## Failed loads by provider and observed cause

The source catalog identifies the providers where the terminal message omits
the source. Each run ID below is for TX. Some messages identify the symptom
only, such as a parser reporting that the response omitted features.

| Provider | Observed cause | Layer and run IDs |
| --- | --- | --- |
| Texas Railroad Commission (RRC), MFT | Connection refused in one December 6 burst (21) | `energy.oilgas_well_bottoms` 21, `energy.oilgas_well_paths` 22, `energy.oilgas_wells` 23, `energy.pipelines` 25. All under `land.rrc_`: `base_air_l` 77, `base_cem_l` 78, `base_cem_p` 79, `base_cit_p` 80, `base_cty_g` 81, `base_cty_k` 82, `base_gov_l` 83, `base_rail_l` 84, `base_road_l` 85, `base_subd_l` 86, `base_subd_labpt` 87, `base_watr_a` 88, `base_watr_l` 89, `survey` 90, `survey_abstracts` 91, `survey_labels` 92, `survey_lines` 93. |
| NASA NCCS HIFLD mirror | Server errors and timeouts (19) | `energy.power_plants` server 77, 27, 141, 137, 260. `energy.retail_service_territories` server 78, 28, 138, 261 and timeout 142. `energy.transmission_lines_hifld` server 81, 31, 141, 262 and timeout 145. `soils.quaternary_faults` server 104, 214 and timeout 218, 290. |
| USGS Energy Resources | Server errors (2) | `energy.solar_plants` 139 and `energy.wind_turbines` 144. |
| USFWS | 504 or connection dropped (4) | `environment.critical_habitat` 504 on 85 and dropped on 35, 149. `environment.critical_habitat_proposed` dropped on 36. |
| Texas Commission on Environmental Quality (TCEQ) | Timeouts or dropped connections (19) | `hydro.assessment_unit_lines` timeouts 40, 154, 264 and dropped 150. `hydro.assessment_units` timeouts 41, 155, 265 and dropped 151. `hydro.stream_segment_areas` timeouts 53, 167 and dropped 163. `hydro.stream_segments` timeouts 54, 168, 268 and dropped 164. `hydro.water_quality_stations` timeouts 57, 171, 270 and dropped 167. |
| USGS Texas FEMA BLE | Response missing ESRIJSON features (4) | `hydro.flood_ble` 44, 158, 154, 266. |
| FEMA NFHL | Unreadable service response (2) | `hydro.flood_fema` 45, 159. |
| USGS 3DHP GeoPackage | Wrong internal layer names (6) | `hydro.flowlines` 46, 160, 156 and `hydro.waterbodies` 55, 169, 165. |
| Geofabrik OpenStreetMap | Missing GDAL `power` column (3) | `energy.transmission_lines_osm` 82, 32, 146. |
| USDA NRCS Soil Data Access | HTTP 403 (4) | `soils.map_units` 103, 217, 213, 289. |
| Texas Water Development Board (TWDB) | Response missing ESRIJSON features, dropped connection, or timeout (4) | `soils.geology_unit_names` invalid response 102, 216, dropped 212, and timeout 288. |
| TxDOT | Response missing ESRIJSON features (1) | `transportation.roads` 86. |
| FAA | Unreadable response or dropped connection (3) | `transportation.military_training_routes` unreadable 84, `transportation.special_use_airspace` unreadable 221, and `transportation.class_airspace` dropped 216. |
| Reference PostgreSQL | TLS connection interrupted while saving progress (1) | `land.rrc_survey_lines` 74. |

## Source definitions and provider behavior

- USGS 3DHP runs used the old `flowline` and `waterbody` names. Existing reference
  revision `ab6b5931326c` corrects the source metadata to
  `hydro_3dhp_all_flowline` and `hydro_3dhp_all_waterbody`. Runs started after
  that commit have unknown outcomes in this log window. Both names appear in
  the GeoPackage metadata from the exact release archive. A range request for
  its first 1 MiB was enough to decompress and inspect that metadata.
  [USGS 3DHP release archive](https://prd-tnm.s3.amazonaws.com/StagedProducts/Hydrography/3DHP/Annual/GPKG/3dhp_all_GPKG_FY26_CONUS_20260112/3dhp_all_CONUS_20260112_GPKG.zip)
- The OSM failures preceded commit `5ec444e`, which normalizes GDAL's
  `osmconf.ini` key/value syntax. The loader passes that file to the OSM driver,
  and `power` appears in the configured `lines` attributes. TX run 142 later
  loaded 41,168 rows.
- ArcGIS query URLs feed GDAL's ESRIJSON driver before PostgreSQL staging. A JSON
  error document or invalid response can lack the required feature collection.
  Provider metadata and bounded queries distinguish an invalid response from
  a source definition that needs correction.
- The configured USDA WFS endpoint returned anonymous capabilities for the
  exact `mapunitpoly` layer name. USDA limits the spatial extent of WFS requests.
  A small anonymous WFS 1.1.0 feature query returned GML with HTTP 200. A Texas
  envelope query returned HTTP 400 and reported that the envelope exceeded the
  10,100 km² cap. The current single-envelope loader cannot load Texas from
  this WFS. The historical 403 and the reproduced 400 are distinct observations.
  [USDA Soil Data Access web service documentation](https://sdmdataaccess.nrcs.usda.gov/WebServiceHelp.aspx)
- USGS Texas BLE layer 8 advertised polygon geometry, `OBJECTID`, JSON,
  GeoJSON and PBF output, and a 2,000-record transfer limit. Its metadata
  advertises pagination and ordering. The seeded query returned 100 features,
  flagged more results, and weighed 50.6 MB. A count query matched 59,038,749
  features across the service. A count with a Texas envelope timed out. In a
  local reproduction, GDAL requested the next offset and exited nonzero after
  that page returned an ArcGIS error object with HTTP 200. Its missing-features
  diagnostic matched the logs, although the historical response bodies are
  unavailable. A source change requires validating the full result and
  confirming Texas coverage.
  [USGS BLE layer 8 metadata](https://txgeo.usgs.gov/arcgis/rest/services/FEMA_EBFE/EBFE/MapServer/8?f=pjson)
- The configured NASA HIFLD retail territory layer returned HTTP 503 during
  the provider check. The TCEQ assessment units metadata request timed out.
  These checks support the logged availability failures. The configured
  providers remain the reference for coverage and licensing.
  [NASA HIFLD retail territories](https://maps.nccs.nasa.gov/mapping/rest/services/hifld_open/energy/FeatureServer/26)
  [TCEQ assessment units](https://gisweb.tceq.texas.gov/arcgis/rest/services/Public/Surface_Water/MapServer/3)
- The RRC survey share returned HTTP 200. Its provider catalog confirms that
  land survey shapefiles are distributed per county.
  [Texas RRC datasets](https://www.rrc.texas.gov/resource-center/research/data-sets-available-for-download/)
- The recurring TCEQ and HIFLD failures affected neighboring layers on the same
  hosts. On December 6, all five TCEQ failures and all seven HIFLD failures
  occurred in runs with no overlap on their respective host. Some December 9
  failures had overlapping runs and some were sequential. The sample supports
  investigating provider availability independently of load scheduling. The
  21 failures in the isolated RRC refusal burst were also sequential, and later
  RRC loads succeeded.
- FEMA NFHL, TxDOT roads, military training routes, and both affected FAA airspace
  layers had successful runs after the failures in the supplied logs. Each
  still benefits from accurate provider error reporting.

## Database and log findings

The RRC survey lines SSL error on run 74 came from the database connection that
recorded progress while GDAL was copying data. It occurred before the swap. This
is separate from the MFT connection refusal on run 93. The same layer also
succeeded on runs 207 and 203. The origin of the disconnect remains unknown.

Startup reconciliation also reported 21 unsuccessful checks outside the 93 load
failures. There were seven connection timeouts, six missing root certificate
paths, four authentication failures, three missing local databases, and one
local connection refusal. Configure a readable CA bundle for verified TLS and
resolve the connection or authentication problem before retrying recovery.
The loader's transactional swap protects the live layer. A database outage
can block staging cleanup and failure recording.

Raw development logs include HTTP request details and database exception
diagnostics. Keep them out of the repository and PR. For routine troubleshooting,
use the failure category, run ID, layer, state, and provider hostname. Avoid
publishing full request URLs, connection strings, certificate paths, or stack
frame locals.

## Loader changes and deployment

- File downloads and GoAnywhere share reads use up to four HTTP attempts.
  Transient status and network failures back off exponentially with jitter.
  Both forms of `Retry-After` are honored up to two minutes. A longer delay
  surfaces the provider error for the maintainer to retry later. Cancellation
  and the load deadline apply while waiting for a shared download or retrying.
- Partial responses and invalid ZIP downloads are excluded from the shared
  cache. After a transport failure, the next attempt starts from an empty
  temporary file.
- GDAL keeps its own bounded retry policy per HTTP request. Retrying the entire
  staging command would repeat all earlier pages and database writes. GDAL
  3.10's native policy does not expose support for provider `Retry-After`.
  The loader also checks GDAL errors before allowing a swap, including errors
  from later ArcGIS pages.
  [GDAL HTTP options](https://gdal.org/en/stable/user/configoptions.html)
- The admin uses the existing error text field. API logs record a category and
  safe diagnostic context, including the run ID, layer, state, provider
  hostname, and HTTP status or SQLSTATE when available. HTTP client wire and
  request URL logging is suppressed.
- Data replacement and the success record commit in one PostgreSQL transaction.
  Progress writes can recover from an interrupted connection during staging.
  The default reference database connection timeout is 15 seconds for both
  SQLAlchemy and GDAL. Set `REFERENCE_DATABASE_CONNECT_TIMEOUT` to override it.
  The CA certificate and TLS mode come from the existing database settings.
- Apply the reference migrations before starting the updated API. Revisions up to
  `53cae0c14fb7` record the installed version and the effective source settings used by
  checks and loads. Reloading a layer records provenance for older loads that
  have only a version string. Revision `53cae0c14fb7` converts fingerprints that still
  match the source settings, so future metadata-only edits preserve verification.
- USDA still needs a statewide retrieval strategy that preserves
  coverage under the provider's area cap. The unbounded BLE query remains subject
  to expensive pages and provider errors. The current samples did not establish
  a reliable bounded BLE query or an equivalent alternate source.
