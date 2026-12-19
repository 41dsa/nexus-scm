BEGIN;
SET LOCAL app.tenant_id='00000000-0000-0000-0000-000000000001';
DO $$
DECLARE t uuid:=current_setting('app.tenant_id')::uuid; o uuid; m uuid; x uuid; y uuid; v uuid; b uuid; p uuid; q uuid; r uuid; a uuid; h uuid; s uuid; u uuid; j uuid; g uuid;
BEGIN
INSERT INTO gov.org(tenant_id,legal_no,code,zone,valid_from) VALUES(t,'L','A','Asia/Shanghai',now()) RETURNING id INTO o;
INSERT INTO gov.person(tenant_id,identity_key,state,valid_from) VALUES(t,'A','active',now()) RETURNING id INTO p;
INSERT INTO gov.person(tenant_id,identity_key,state,valid_from) VALUES(t,'B','active',now()) RETURNING id INTO q;
INSERT INTO plan.material(tenant_id,code,uom,family,valid_from) VALUES(t,'MCU-3201','EA','chip',now()) RETURNING id INTO m;
INSERT INTO logi.site(tenant_id,org_id,code,kind,zone,calendar) VALUES(t,o,'A','WH','Asia/Shanghai','D') RETURNING id INTO x;
INSERT INTO logi.site(tenant_id,org_id,code,kind,zone,calendar) VALUES(t,o,'B','WH','Asia/Shanghai','D') RETURNING id INTO y;
BEGIN
INSERT INTO logi.site(tenant_id,org_id,code,kind,zone,calendar) VALUES(gen_random_uuid(),o,'C','WH','Asia/Shanghai','D');
RAISE EXCEPTION 'miss foreign tenant';
EXCEPTION WHEN foreign_key_violation THEN NULL; END;
BEGIN
INSERT INTO logi.stock(tenant_id,site_id,material_id,bin_code,lot,good,blocked,reserved,rev) VALUES(t,x,m,'01','L',900,50,851,1);
RAISE EXCEPTION 'miss stock';
EXCEPTION WHEN check_violation THEN NULL; END;
INSERT INTO logi.move(tenant_id,origin_id,target_id,material_id,ref_no,qty,shipped,received) VALUES(t,x,y,m,'M',700,700,0) RETURNING id INTO h;
INSERT INTO logi.receipt(tenant_id,move_id,external,qty,released,rejected,received_at) VALUES(t,h,'R',400,0,0,now());
INSERT INTO logi.receipt(tenant_id,move_id,external,qty,released,rejected,received_at) VALUES(t,h,'R',400,0,0,now()) ON CONFLICT DO NOTHING;
BEGIN
INSERT INTO logi.receipt(tenant_id,move_id,external,qty,released,rejected,received_at) VALUES(t,h,'R2',301,0,0,now());
RAISE EXCEPTION USING ERRCODE='XX000';
EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'receipt exceeds shipment' THEN RAISE; END IF; END;
IF (SELECT received FROM logi.move WHERE id=h)<>400 THEN RAISE EXCEPTION 'wrong receipt'; END IF;
INSERT INTO gov.route(tenant_id,org_id,level,min_amt,currency,steps,valid_from) VALUES(t,o,1,0,'CNY','[1]',now()) RETURNING id INTO r;
INSERT INTO decide.approval(tenant_id,move_id,route_id,applicant_id,digest,chain,state,expires_at) VALUES(t,h,r,p,'hash','[1]','pending',now()+interval '1 day') RETURNING id INTO a;
BEGIN
INSERT INTO decide.vote(tenant_id,approval_id,reviewer_id,step,verdict,reason) VALUES(t,a,p,1,'approve','ok');
RAISE EXCEPTION USING ERRCODE='XX000';
EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'invalid reviewer or state' THEN RAISE; END IF; END;
BEGIN
INSERT INTO decide.action(tenant_id,approval_id,request_key,target,seq,payload,state) VALUES(t,a,'K','WMS',1,'{"kind":"loss","qty":"320"}','ready');
RAISE EXCEPTION USING ERRCODE='XX000';
EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'no active approval' THEN RAISE; END IF; END;
INSERT INTO decide.vote(tenant_id,approval_id,reviewer_id,step,verdict,reason) VALUES(t,a,q,1,'approve','ok');
UPDATE decide.approval SET state='approved' WHERE id=a;
INSERT INTO decide.action(tenant_id,approval_id,request_key,target,seq,payload,state) VALUES(t,a,'K','WMS',1,'{"kind":"loss","qty":"320"}','ready') RETURNING id INTO j;
BEGIN
UPDATE decide.action SET state='done' WHERE id=j;
RAISE EXCEPTION USING ERRCODE='XX000';
EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'receipt required' THEN RAISE; END IF; END;
INSERT INTO decide.ack(tenant_id,action_id,external,state,rev,event_key,evidence) VALUES(t,j,'A','success',1,'E','file');
UPDATE decide.action SET state='done' WHERE id=j;
INSERT INTO gov.request_record(tenant_id,org_id,principal,operation,request_key,digest,expires_at)
 VALUES(t,o,'test','loss','unique-001','d',now()+interval '1 day');
BEGIN
 INSERT INTO gov.request_record(tenant_id,org_id,principal,operation,request_key,digest,expires_at)
 VALUES(t,o,'test','loss','unique-001','different',now()+interval '1 day');
 RAISE EXCEPTION 'duplicate request accepted';
EXCEPTION WHEN unique_violation THEN NULL; END;
INSERT INTO logi.transfer_event(tenant_id,move_id,action_id,external_key,kind,qty,occurred_at) VALUES(t,h,j,'loss:1','loss',30,now());
INSERT INTO logi.transfer_event(tenant_id,move_id,action_id,external_key,kind,qty,occurred_at) VALUES(t,h,j,'loss:1','loss',30,now()) ON CONFLICT DO NOTHING;
BEGIN
 INSERT INTO logi.receipt(tenant_id,move_id,external,qty,released,rejected,received_at) VALUES(t,h,'R3',271,0,0,now());
 RAISE EXCEPTION 'excess receipt';
EXCEPTION WHEN check_violation THEN NULL; END;
IF (SELECT shipped-received-lost-returned FROM logi.move WHERE id=h)<>270 THEN RAISE EXCEPTION 'wrong balance'; END IF;
INSERT INTO fin.voucher(tenant_id,org_id,period,ref_no,seq,item,amount,currency,used) VALUES(t,o,current_date,'V',1,'cost',100,'CNY',0) RETURNING id INTO v;
INSERT INTO fin.benefit(tenant_id,author_id,kind,cost,residual,overlap,gross,hours,currency,conclusion) VALUES(t,p,'direct',0,0,0,100,0,'CNY','test') RETURNING id INTO b;
INSERT INTO fin.share(tenant_id,value_id,voucher_id,reviewer_id,amount,ref_no) VALUES(t,b,v,q,70,'S') RETURNING id INTO s;
BEGIN
INSERT INTO fin.share(tenant_id,value_id,voucher_id,reviewer_id,amount,ref_no) VALUES(t,b,v,q,40,'S2');
RAISE EXCEPTION USING ERRCODE='XX000';
EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'invalid allocation' THEN RAISE; END IF; END;
IF (SELECT used FROM fin.voucher WHERE id=v)<>70 THEN RAISE EXCEPTION 'bad balance'; END IF;
INSERT INTO fin.share(tenant_id,value_id,voucher_id,reviewer_id,amount,ref_no,reversal_id) VALUES(t,b,v,q,70,'S3',s);
IF (SELECT used FROM fin.voucher WHERE id=v)<>0 THEN RAISE EXCEPTION 'bad reversal'; END IF;
INSERT INTO gov.snapshot(tenant_id,org_id,cutoff,definition,manifest,archive,state) VALUES(t,o,now(),'v','h','file','building') RETURNING id INTO g;
BEGIN
UPDATE gov.snapshot SET state='sealed' WHERE id=g;
RAISE EXCEPTION USING ERRCODE='XX000';
EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'empty snapshot' THEN RAISE; END IF; END;
INSERT INTO gov.connector(tenant_id,org_id,source_key,scope_key,secret_ref,schedule,cursor_seq) VALUES(t,o,'ERP','A','key','daily',1) RETURNING id INTO r;
INSERT INTO gov.batch(tenant_id,connector_id,checksum,from_seq,to_seq,expected,actual,state) VALUES(t,r,'h',1,1,1,1,'ready') RETURNING id INTO u;
INSERT INTO plan.member(tenant_id,snapshot_id,batch_id,from_seq,to_seq,rev) VALUES(t,g,u,1,1,'1');
UPDATE gov.snapshot SET state='sealed' WHERE id=g;
INSERT INTO gov.publication(tenant_id,org_id,area,snapshot_id) VALUES(t,o,'A',g);
END $$;
CREATE ROLE nexus_temp_reader;
GRANT USAGE ON SCHEMA gov TO nexus_temp_reader;
GRANT SELECT ON gov.org TO nexus_temp_reader;
SET LOCAL ROLE nexus_temp_reader;
DO $$ BEGIN IF (SELECT count(*) FROM gov.org)<>1 THEN RAISE EXCEPTION 'own rows'; END IF; END $$;
SET LOCAL app.tenant_id='00000000-0000-0000-0000-000000000002';
DO $$ BEGIN IF EXISTS(SELECT 1 FROM gov.org) THEN RAISE EXCEPTION 'tenant leak'; END IF; END $$;
ROLLBACK;
