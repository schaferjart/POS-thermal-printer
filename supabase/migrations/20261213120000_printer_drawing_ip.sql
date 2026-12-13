-- send_print: sign ShowMeMo drawings with the address they were sent from.
--
-- Same signature and grants as before (create or replace keeps both); the only
-- change is the block that sets payload.ip for drawings.

-- Queue a print. With `device` (name or id) it goes to that device only;
-- without, one job per active device subscribed to `source`.
-- Returns {"jobs": [ids], "rate_limited": [device names skipped]}.
-- A ShowMeMo drawing (payload.kind = 'drawing') gets the sender's address as
-- payload.ip: the card is signed with it and stamped with the time and weather
-- there. It is read from the request, never taken from the caller.
create or replace function printer.send_print(source text, template text, payload jsonb,
                                   device text default null)
returns jsonb
language plpgsql security definer set search_path = ''
as $$
#variable_conflict use_variable
declare
  -- ponytail: one limit for every source; make it a column if sources need different ones.
  source_limit constant int := 60;
  v_dev     record;
  v_payload jsonb;
  v_seen    int;
  v_id      bigint;
  v_jobs    bigint[] := '{}';
  v_skipped text[]   := '{}';
  v_matched int      := 0;
  v_ip      text;
begin
  if source is null or source !~ '^[A-Za-z0-9._:-]{1,64}$' then
    raise exception 'invalid_source' using hint = '1-64 chars: letters, digits . _ : -';
  end if;
  if template is null or template not in ('markdown', 'image', 'slices', 'showmemo') then
    raise exception 'invalid_template' using hint = 'markdown, image, slices or showmemo';
  end if;
  if payload is null or jsonb_typeof(payload) <> 'object' then
    raise exception 'invalid_payload' using hint = 'payload must be a JSON object';
  end if;
  if octet_length(payload::text) > 65536 then
    raise exception 'payload_too_large' using hint = 'send images as image_url, not base64';
  end if;
  if template = 'showmemo' and coalesce(payload ->> 'object_id', '') !~ '^\d+$' then
    raise exception 'invalid_payload' using hint = 'showmemo needs a numeric object_id';
  end if;
  if (select count(*) from printer.jobs j
      where j.source = source and j.created_at > now() - interval '1 hour') >= source_limit then
    raise exception 'rate_limited' using hint = format('max %s jobs per hour per source', source_limit);
  end if;

  payload := payload - 'ip';
  if template = 'showmemo' and payload ->> 'kind' = 'drawing' then
    -- PostgREST exposes the request headers; the first hop is the visitor.
    begin
      v_ip := nullif(trim(split_part(
        current_setting('request.headers', true)::json ->> 'x-forwarded-for', ',', 1)), '');
      if v_ip is not null then
        payload := payload || jsonb_build_object('ip', host(v_ip::inet));
      end if;
    exception when others then
      null;   -- no headers (SQL editor) or not an address: the card says Unknown
    end;
  end if;

  for v_dev in
    select d.id, d.name, d.hourly_limit
    from printer.devices d
    where d.active
      and case when device is null then source = any (d.subscriptions)
               else d.name = device or d.id::text = device end
  loop
    v_matched := v_matched + 1;
    if (select count(*) from printer.jobs j
        where j.device_id = v_dev.id and j.created_at > now() - interval '1 hour') >= v_dev.hourly_limit then
      v_skipped := v_skipped || v_dev.name;
      continue;
    end if;

    v_payload := payload;
    if template = 'showmemo' then
      -- How often this printer got this artwork before: the device prints
      -- times_before + 1 strips (2nd download -> 2 strips).
      select count(*) into v_seen
      from printer.jobs j
      where j.device_id = v_dev.id and j.template = 'showmemo'
        and j.payload ->> 'object_id' = payload ->> 'object_id';
      v_payload := payload || jsonb_build_object('times_before', v_seen);
    end if;

    insert into printer.jobs (source, template, payload, device_id)
    values (source, template, v_payload, v_dev.id)
    returning id into v_id;
    v_jobs := v_jobs || v_id;
  end loop;

  if device is not null and v_matched = 0 then
    raise exception 'unknown_device' using hint = 'no active device with that name or id';
  end if;
  return jsonb_build_object('jobs', to_jsonb(v_jobs), 'rate_limited', to_jsonb(v_skipped));
end $$;
