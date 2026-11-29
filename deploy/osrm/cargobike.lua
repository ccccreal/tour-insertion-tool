-- Cargo bike without motor, with hills.
--
-- Based on OSRM's bicycle profile (same folder in the OSRM image, /opt),
-- changed for heavy cargo bikes:
--   * no steps, no trains/ferries as a shortcut, no ways tagged
--     cargo_bike=no or narrower than CARGO_WIDTH_M
--   * travel time per segment from the slope (elevation raster):
--       uphill   the rider keeps a steady power (CARGO_POWER_W) against
--                gravity, rolling and air resistance; never faster than
--                on flat ground, never slower than pushing (4 km/h)
--       downhill a little faster than on flat ground, at most
--                CARGO_MAX_DOWN_KMH (brakes, load, town traffic)
--   * steep climbs get an extra weight, so that a flatter way is chosen
--     when it is not much longer (durations stay real)
--
-- Elevation: a plain text grid (one row per line, north to south,
-- decimetres) and a .meta file "lon_min lon_max lat_min lat_max nrows ncols",
-- both made by deploy/osrm/build.sh. Path: OSRM_ELEVATION (without suffix).
--
-- Flat speed: 15 km/h (OSRM's bicycle default). The tour tool scales the
-- times to each vehicle's own speed.

local base = require('bicycle')

local function env_number(name, default)
  local value = tonumber(os.getenv(name) or '')
  if value == nil then return default end
  return value
end

local MASS_KG      = env_number('CARGO_MASS_KG', 160)    -- rider + bike + load
local POWER_W      = env_number('CARGO_POWER_W', 180)    -- sustained, uphill
local ROLL_N       = env_number('CARGO_ROLL_N', 20)      -- rolling + air at low speed
local MAX_DOWN_KMH = env_number('CARGO_MAX_DOWN_KMH', 22)
local PUSH_KMH     = 4
local STEEP        = env_number('CARGO_STEEP', 0.04)     -- grade above which climbs get extra weight
local STEEP_FACTOR = env_number('CARGO_STEEP_FACTOR', 8)  -- extra weight per grade above STEEP
local MAX_GRADE    = 0.30                                 -- larger values are raster noise
local NO_DATA      = -9000                                -- decimetres; outside the model
local G = 9.81

local function read_meta(path)
  local file = io.open(path, 'r')
  if not file then
    error('elevation meta file not found: ' .. path)
  end
  local text = file:read('*a')
  file:close()
  local v = {}
  for number in text:gmatch('[-%d%.]+') do v[#v + 1] = tonumber(number) end
  if #v ~= 6 then error('bad elevation meta file: ' .. path) end
  return v
end

function setup()
  local profile = base.setup()
  profile.properties.force_split_edges = true      -- one slope per segment
  profile.use_public_transport = false
  profile.exclude_cargo_bike = true
  profile.width = env_number('CARGO_WIDTH_M', 1.0)
  profile.pedestrian_speeds.steps = nil
  profile.cargo = {}

  local elevation = os.getenv('OSRM_ELEVATION')
  if elevation and elevation ~= '' then
    local m = read_meta(elevation .. '.meta')
    profile.cargo.raster = raster:load(elevation .. '.asc', m[1], m[2], m[3], m[4], m[5], m[6])
    profile.cargo.has_raster = true
  else
    io.write('cargobike.lua: no OSRM_ELEVATION, planning without hills\n')
    profile.cargo.has_raster = false
  end
  return profile
end

-- speed factor (new speed / flat speed) for a grade, flat speed in m/s
local function speed_factor(grade, flat)
  if grade > 0 then
    local uphill = POWER_W / (ROLL_N + MASS_KG * G * grade)
    local speed = math.min(flat, math.max(uphill, PUSH_KMH / 3.6))
    return speed / flat
  end
  local downhill = math.min(flat * (1 - 3 * grade), MAX_DOWN_KMH / 3.6)
  return math.max(downhill, flat) / flat
end

function process_segment(profile, segment)
  if not profile.cargo.has_raster or segment.distance <= 0 or segment.duration <= 0 then
    return
  end
  local source = raster:interpolate(profile.cargo.raster, segment.source.lon, segment.source.lat)
  local target = raster:interpolate(profile.cargo.raster, segment.target.lon, segment.target.lat)
  local invalid = source.invalid_data()
  if source.datum == invalid or target.datum == invalid
      or source.datum < NO_DATA or target.datum < NO_DATA then
    return
  end
  local grade = (target.datum - source.datum) / 10 / segment.distance
  grade = math.max(-MAX_GRADE, math.min(MAX_GRADE, grade))
  local flat = segment.distance / segment.duration
  if flat <= PUSH_KMH / 3.6 + 0.01 then
    return                                    -- pushing already (footway, ...)
  end
  local factor = speed_factor(grade, flat)
  segment.duration = segment.duration / factor
  local extra = 1
  if grade > STEEP then
    extra = 1 + STEEP_FACTOR * (grade - STEEP)
  end
  segment.weight = segment.weight / factor * extra
end

return {
  setup = setup,
  process_way = base.process_way,
  process_node = base.process_node,
  process_turn = base.process_turn,
  process_segment = process_segment
}
