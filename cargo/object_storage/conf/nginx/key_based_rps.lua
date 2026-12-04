local bit = require "bit"
local cjson = require "cjson.safe"
local limit_req = require "resty.limit.req"
local resty_sha256 = require "resty.sha256"
local to_hex = require("resty.string").to_hex

local _M = {}

local SECRETS = ngx.shared.s3_key_secrets
local LIMITS_DICT = "s3_rate_limits"
local KEY_LOOKUP = "/_cargo/garage-key"
local SECRET_TTL_SECONDS = 60
local MISSING_KEY_TTL_SECONDS = 10
local LOOKUPS_PER_SECOND = 5
local CLOCK_SKEW_SECONDS = 900
local MAX_PRESIGNED_EXPIRY_SECONDS = 604800
local ALGORITHM = "AWS4-HMAC-SHA256"
local ACCESS_KEY_PATTERN = [[^GK[0-9a-f]{24}$]]
local SLOW_DOWN = '<?xml version="1.0" encoding="UTF-8"?>\n'
	.. "<Error><Code>SlowDown</Code><Message>Please reduce your request rate.</Message></Error>"

local function sha256(data)
	local hash = resty_sha256:new()
	hash:update(data)
	return hash:final()
end

local function hmac_sha256(key, message)
	if #key > 64 then
		key = sha256(key)
	end
	key = key .. string.rep("\0", 64 - #key)
	local inner, outer = {}, {}
	for index = 1, 64 do
		local byte = key:byte(index)
		inner[index] = string.char(bit.bxor(byte, 0x36))
		outer[index] = string.char(bit.bxor(byte, 0x5c))
	end
	return sha256(table.concat(outer) .. sha256(table.concat(inner) .. message))
end

local function uri_encode(value)
	return (value:gsub("[^%w%-%._~]", function(character)
		return string.format("%%%02X", character:byte())
	end))
end

local function as_string(value)
	return type(value) == "string" and value or nil
end

local function get_signed_request()
	local authorization = ngx.var.http_authorization
	if authorization and authorization:sub(1, #ALGORITHM + 1) == ALGORITHM .. " " then
		return {
			credential = authorization:match("Credential=([^,%s]+)"),
			signed_headers = authorization:match("SignedHeaders=([^,%s]+)"),
			signature = authorization:match("Signature=(%x+)"),
			date = ngx.var.http_x_amz_date,
			payload_hash = ngx.var.http_x_amz_content_sha256,
		}
	end

	local args = ngx.req.get_uri_args(0)
	if args["X-Amz-Algorithm"] == ALGORITHM then
		return {
			credential = as_string(args["X-Amz-Credential"]),
			signed_headers = as_string(args["X-Amz-SignedHeaders"]),
			signature = as_string(args["X-Amz-Signature"]),
			date = as_string(args["X-Amz-Date"]),
			expires = as_string(args["X-Amz-Expires"]),
			payload_hash = "UNSIGNED-PAYLOAD",
			is_presigned = true,
		}
	end
end

-- Both sides are UTC fields read as local time, so the offset cancels out.
local function get_age_seconds(amz_date)
	local year, month, day, hour, minute, second = amz_date:match("^(%d%d%d%d)(%d%d)(%d%d)T(%d%d)(%d%d)(%d%d)Z$")
	if not year then
		return nil
	end
	local signed_at = os.time({
		year = tonumber(year),
		month = tonumber(month),
		day = tonumber(day),
		hour = tonumber(hour),
		min = tonumber(minute),
		sec = tonumber(second),
		isdst = false,
	})
	return os.time(os.date("!*t", ngx.time())) - signed_at
end

local function is_current(request)
	local age = get_age_seconds(request.date)
	-- No age or 15 mins in the future
	if not age or age < -CLOCK_SKEW_SECONDS then
		return false
	end
	-- Not presigned request then ensure signed in the last 15 mins
	if not request.is_presigned then
		return age <= CLOCK_SKEW_SECONDS
	end
	-- Presigned then we make sure it's in the presigned limits
	local expires = tonumber(request.expires)
	return expires ~= nil and expires <= MAX_PRESIGNED_EXPIRY_SECONDS and age <= expires
end

local function get_canonical_query(is_presigned)
	local pairs_by_key = {}
	for key, value in pairs(ngx.req.get_uri_args(0)) do
		if not (is_presigned and key == "X-Amz-Signature") then
			local values = type(value) == "table" and value or { value }
			for _, item in ipairs(values) do
				pairs_by_key[#pairs_by_key + 1] = { uri_encode(key), uri_encode(item == true and "" or item) }
			end
		end
	end
	table.sort(pairs_by_key, function(left, right)
		if left[1] ~= right[1] then
			return left[1] < right[1]
		end
		return left[2] < right[2]
	end)

	local items = {}
	for index, pair in ipairs(pairs_by_key) do
		items[index] = pair[1] .. "=" .. pair[2]
	end
	return table.concat(items, "&")
end

local function get_canonical_headers(signed_headers)
	local headers = ngx.req.get_headers(0)
	local lines = {}
	for name in signed_headers:gmatch("[^;]+") do
		local value = headers[name]
		if value == nil then
			return nil
		end
		if type(value) == "table" then
			value = table.concat(value, ",")
		end
		local trimmed = value:gsub("^%s+", ""):gsub("%s+$", "")
		lines[#lines + 1] = name .. ":" .. (trimmed:gsub("%s+", " "))
	end
	return table.concat(lines, "\n") .. "\n"
end

local function get_canonical_request(request)
	local canonical_headers = get_canonical_headers(request.signed_headers)
	if not canonical_headers then
		return nil
	end
	local path = ngx.var.request_uri:match("^[^?]*")
	return table.concat({
		ngx.req.get_method(),
		path ~= "" and path or "/",
		get_canonical_query(request.is_presigned),
		canonical_headers,
		request.signed_headers,
		request.payload_hash,
	}, "\n")
end

local function is_signature_valid(request, scope, secret)
	local scope_date, region, service = scope:match("^(%d+)/([^/]+)/([^/]+)/aws4_request$")
	local canonical_request = scope_date and get_canonical_request(request)
	if not canonical_request then
		return false
	end

	local string_to_sign = table.concat({ ALGORITHM, request.date, scope, to_hex(sha256(canonical_request)) }, "\n")
	local signing_key = hmac_sha256(
		hmac_sha256(hmac_sha256(hmac_sha256("AWS4" .. secret, scope_date), region), service),
		"aws4_request"
	)
	return to_hex(hmac_sha256(signing_key, string_to_sign)) == request.signature:lower()
end

local function is_lookup_allowed()
	local limiter = limit_req.new(LIMITS_DICT, LOOKUPS_PER_SECOND, LOOKUPS_PER_SECOND)
	return limiter:incoming("lookup:" .. ngx.var.binary_remote_addr, true) ~= nil
end

-- The key's secret from the gateway's own Garage, cached briefly so rotation and removal reach
-- the proxy within a minute. An empty cached value remembers a key Garage does not hold.
local function get_secret(access_key)
	local secret = SECRETS:get(access_key)
	if secret then
		return secret ~= "" and secret or nil
	end
	if not is_lookup_allowed() then
		return nil
	end

	local response = ngx.location.capture(KEY_LOOKUP, {
		method = ngx.HTTP_GET,
		args = { id = access_key, showSecretKey = "true" },
	})
	if response.status == ngx.HTTP_OK then
		local key = cjson.decode(response.body)
		secret = key and as_string(key.secretAccessKey)
	end
	if secret then
		SECRETS:set(access_key, secret, SECRET_TTL_SECONDS)
	elseif response.status == ngx.HTTP_BAD_REQUEST or response.status == ngx.HTTP_NOT_FOUND then
		SECRETS:set(access_key, "", MISSING_KEY_TTL_SECONDS)
	else
		ngx.log(ngx.WARN, "garage key lookup for ", access_key, " answered ", response.status)
	end
	return secret
end

local function get_verified_access_key()
	local request = get_signed_request()
	if not request then
		return nil
	end
	for _, field in ipairs({ "credential", "signed_headers", "signature", "date", "payload_hash" }) do
		if not request[field] then
			return nil
		end
	end
	if not is_current(request) then
		return nil
	end

	local access_key, scope = request.credential:match("^([^/]+)/(.+)$")
	if not (access_key and ngx.re.find(access_key, ACCESS_KEY_PATTERN, "jo")) then
		return nil
	end

	local secret = get_secret(access_key)
	if secret and is_signature_valid(request, scope, secret) then
		return access_key
	end
end

local function slow_down()
	ngx.status = ngx.HTTP_SERVICE_UNAVAILABLE
	ngx.header["Content-Type"] = "application/xml"
	ngx.header["Retry-After"] = "1"
	ngx.print(SLOW_DOWN)
	return ngx.exit(ngx.HTTP_SERVICE_UNAVAILABLE)
end

local function throttle(allowance, rate)
	local limiter = limit_req.new(LIMITS_DICT, rate, rate)
	local delay, err = limiter:incoming(allowance, true)
	if delay then
		if delay >= 0.001 then
			ngx.sleep(delay)
		end
		return
	end
	if err == "rejected" then
		return slow_down()
	end
	ngx.log(ngx.ERR, "rate limiter failed for ", allowance, ": ", err)
end

-- Charges the access key only once its SigV4 signature checks out and is still current, so a
-- leaked access key or a replayed old request cannot spend a genuine client's allowance; anything else is charged to the client address.
-- Garage still judges every signature. A rate of 0 lifts the cap.
function _M.enforce(rate)
	if not rate or rate <= 0 then
		return
	end
	local access_key = get_verified_access_key()
	throttle(access_key and ("key:" .. access_key) or ("address:" .. ngx.var.binary_remote_addr), rate)
end

return _M
