IRC リファレンス

前提
    IRC ネットワークにとって、接続されているクライアントは1つに見える
    本機能は、その接続を、IRC クライアントの接続を受けることで共有する
    本機能は、接続先の IRC サーバに対してクライアントとして振る舞い、IRC クライアントに対してサーバとして振る舞う
    ニックネームやチャンネル名の照合は、005（ISUPPORT）で接続先の IRC サーバが宣言する CASEMAPPING に従う。rfc1459 系では英小文字への折りたたみに加えて `[]\^` から `{}|~` への変換（strict-rfc1459 では `[]\` のみ）を、ascii およびその他の宣言では英小文字への折りたたみだけを行う。宣言が切り替わると、参加状態・メンバー表などの保持状態のキーも組み替える。途中での否定（`-CASEMAPPING`）は rfc1459 へ戻す。非 ASCII 文字の大文字・小文字の区別は折りたたまない。IRC クライアント口の登録時に広告する 005 はこの追跡中の実値（CHANTYPES、PREFIX、CASEMAPPING に、判明している場合は NICKLEN、STATUSMSG、CHANMODES）で組み立てる

決め方
    IRC クライアントがつながっているときは、届いたメッセージを反対側へ通すのが原則である
        接続先の IRC サーバから来たものは、発信元をそのままに、全ての IRC クライアントへ送る
        IRC クライアントから来たものは、本機能が、その接続の行として接続先の IRC サーバへ送る
    例外は、登録と交渉、死活確認、その接続を終わらせるもの、本機能自身のやり取りへの応答で、項目ごとに定める
    IRC クライアントがいないときは、接続先の IRC サーバから来たものは全て本機能が受け取り、送るのは本機能が自分で発するものだけである
    項目の決めは、世間一般の IRC クライアントと IRC サーバの振る舞いに従う

コマンド
    PASS
        IRC クライアントから: 本機能が相手をする
        接続先の IRC サーバから: 来ない
        本機能が自分で: 登録のときに送る。サーバパスワードが設定されているとき
    NICK
        IRC クライアントから: 本機能が相手をする。名乗られたニックは、その接続のニックに合わせる
        接続先の IRC サーバから: 通す。ニックの変更の通知である
        本機能が自分で: 登録のときに送る。ニックが使われているときは、印を付けて送り直す
    USER
        IRC クライアントから: 本機能が相手をする
        接続先の IRC サーバから: 来ない
        本機能が自分で: 登録のときに送る
    OPER
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    MODE
        IRC クライアントから: 通す
        接続先の IRC サーバから: 通す。保持する状態にも取り込む
        本機能が自分で: 自分のユーザモードとして送ることがある。自動なると（op）が有効なときは、信頼ニックが参加したチャンネルで、本機能がそのニックへ +o を送ることがある
    SERVICE
        IRC クライアントから: 対象外
        接続先の IRC サーバから: 対象外
        本機能が自分で: 発しない。サーバ間のコマンドで、本機能は当事者にならない
    QUIT
        IRC クライアントから: 本機能との接続を終わらせる。通さない
        接続先の IRC サーバから: 通す。他者の退出である
        本機能が自分で: 終了のときに送る
    SQUIT
        IRC クライアントから: 対象外
        接続先の IRC サーバから: 対象外
        本機能が自分で: 発しない。サーバ間のコマンドで、本機能は当事者にならない
    JOIN
        IRC クライアントから: 通す。その接続の参加になる
        接続先の IRC サーバから: 通す
        本機能が自分で: 登録が済んだときに、設定されたチャンネルへ送る。再joinが有効なときは、追放された設定チャンネルへ送り直すことがある。自動インバイト受けが有効なときは、招待されたチャンネルへ送ることがある。op取り直しが有効で、設定チャンネルに本機能だけが残ってopを持たないときは、退出した後に送り直すことがある（メンバー一覧が確定した後、単独の期間につき1回だけ試す）
    PART
        IRC クライアントから: 通す。その接続の退出になる
        接続先の IRC サーバから: 通す
        本機能が自分で: 設定による退出として送ることがある。op取り直しが有効で、設定チャンネルに本機能だけが残ってopを持たないときは、opを取り直すために退出して入り直すことがある
    TOPIC
        IRC クライアントから: 通す。照会と設定のどちらもである
        接続先の IRC サーバから: 通す
        本機能が自分で: 発しない
    NAMES
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない。応答は数値応答で届く
        本機能が自分で: 発しない
    LIST
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない。応答は数値応答で届く
        本機能が自分で: 発しない
    INVITE
        IRC クライアントから: 通す
        接続先の IRC サーバから: 通す。招待は IRC クライアントへ届く。自動インバイト受けが有効で招待主が信頼ニックのときは、本機能がそのチャンネルへの参加を送ることがある（同報は従来どおり行う）
        本機能が自分で: 発しない
    KICK
        IRC クライアントから: 通す
        接続先の IRC サーバから: 通す。本機能が追放されたときは、そのチャンネルの保持する状態を捨てる。再joinが有効で追放されたチャンネルが設定チャンネルに含まれる場合は、遅延後に参加を試みることがある（設定外のチャンネルでは戻らない）
        本機能が自分で: 発しない
    PRIVMSG
        IRC クライアントから: 通す
        接続先の IRC サーバから: 通す。その接続のニックに宛てた私信も、全ての IRC クライアントへ渡る
        本機能が自分で: 自分の発言として送る
    NOTICE
        IRC クライアントから: 通す
        接続先の IRC サーバから: 通す
        本機能が自分で: 自分の通知として送る
    MOTD
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない。応答は数値応答で届く
        本機能が自分で: 発しない
    LUSERS
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    VERSION
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    STATS
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    LINKS
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    TIME
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    CONNECT
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    TRACE
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    ADMIN
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    INFO
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    SERVLIST
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    SQUERY
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    WHO
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない。応答は数値応答で届く
        本機能が自分で: 発しない。状態は、届いた行を届いた順に適用して作る
    WHOIS
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    WHOWAS
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    KILL
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    PING
        IRC クライアントから: 上流接続が登録済みなら上流へ変換して送り、上流の PONG を全クライアントへ中継する。未登録時と上流へ送れなかった場合のみ、本機能が PONG で答える
        接続先の IRC サーバから: 本機能が PONG で答える
        本機能が自分で: 接続先の IRC サーバへ、死活確認として送る
    PONG
        IRC クライアントから: 本機能が受ける（何もしない）
        接続先の IRC サーバから: 全ての IRC クライアントへ中継する（上流の PING への応答は本機能が自ら送るため、通常はクライアント由来の PING への上流の応答が該当する）
        本機能が自分で: 上流の PING への応答として送る。クライアント由来の PING が上流へ送れなかった場合と未登録時は、クライアントへローカルで PONG を返す
    ERROR
        IRC クライアントから: 来ない
        接続先の IRC サーバから: 本機能が受け、その接続を終わらせる
        本機能が自分で: IRC クライアントとの接続で、行の形式が不正なときに送る
    AWAY
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: IRC クライアントがいないときに送り、つながったら戻す
    REHASH
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    DIE
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    RESTART
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    SUMMON
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    USERS
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    WALLOPS
        IRC クライアントから: 通す。その接続の行として送る。効力は、その接続の権限で決まる
        接続先の IRC サーバから: 通す
        本機能が自分で: 発しない
    USERHOST
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    ISON
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない
    CAP
        IRC クライアントから: 本機能が相手をする
        接続先の IRC サーバから: 本機能が受ける。交渉の応答である
        本機能が自分で: 登録のときに LS を送り、応答を受けて END を送る。sasl が提供されていれば、REQ で要求する
    AUTHENTICATE
        IRC クライアントから: 本機能が相手をする。IRC クライアントに対して SASL は提供しない
        接続先の IRC サーバから: 本機能がやり取りする。SASL の認証の応答である
        本機能が自分で: SASL の認証のときに送る。認証情報が設定されているとき
    HELP
        IRC クライアントから: 通す
        接続先の IRC サーバから: 来ない
        本機能が自分で: 発しない

数値応答
    接続先の IRC サーバから来た数値応答は、原則として、接続中の全ての IRC クライアントへ同報される
        行為や照会をしたクライアントだけを特定して宛先を絞る仕掛けはない。あるクライアントの WHOIS／NAMES／LIST 等への照会への応答は、他のクライアントにも届く
        例外として、本機能自身の登録・交渉・参加への応答は本機能が受けて同報しない。具体的には、自分の参加への NAMES 応答（353／366）、参加失敗の数値応答（403／405／471／473／474／475）、本機能が自動で送った AWAY への 305／306、自分の MODE 照会への 221、登録中に受け取る MOTD 応答（372／375／376／422）である
    IRC クライアントがいないときは、届いた数値応答は全て本機能が受ける
    STARTTLS は実装していない。本機能が STARTTLS を要求・交渉することはなく、670／691 への特別な扱いもない

    IRC クライアントへ届くもの（全クライアントへ同報される）
        LUSERS への応答
            251 RPL_LUSERCLIENT、252 RPL_LUSEROP、253 RPL_LUSERUNKNOWN、254 RPL_LUSERCHANNELS、255 RPL_LUSERME
        MOTD への応答
            375 RPL_MOTDSTART、372 RPL_MOTD、376 RPL_ENDOFMOTD、422 ERR_NOMOTD
        ADMIN への応答
            256 RPL_ADMINME、257 RPL_ADMINLOC1、258 RPL_ADMINLOC2、259 RPL_ADMINEMAIL、423 ERR_NOADMININFO
        INFO への応答
            371 RPL_INFO、373 RPL_INFOSTART、374 RPL_ENDOFINFO
        VERSION への応答
            351 RPL_VERSION
        TIME への応答
            391 RPL_TIME
        STATS と SERVLIST への応答
            211 RPL_STATSLINKINFO、212 RPL_STATSCOMMANDS、213 RPL_STATSCLINE、214 RPL_STATSNLINE、215 RPL_STATSILINE、216 RPL_STATSKLINE、217 RPL_STATSQLINE、218 RPL_STATSYLINE、219 RPL_ENDOFSTATS、231 RPL_SERVICEINFO、232 RPL_ENDOFSERVICES、233 RPL_SERVICE、234 RPL_SERVLIST、235 RPL_SERVLISTEND、240 RPL_STATSVLINE、241 RPL_STATSLLINE、242 RPL_STATSUPTIME、243 RPL_STATSOLINE、244 RPL_STATSHLINE、246 RPL_STATSPING、247 RPL_STATSBLINE、250 RPL_STATSDLINE
        TRACE への応答
            200 RPL_TRACELINK、201 RPL_TRACECONNECTING、202 RPL_TRACEHANDSHAKE、203 RPL_TRACEUNKNOWN、204 RPL_TRACEOPERATOR、205 RPL_TRACEUSER、206 RPL_TRACESERVER、207 RPL_TRACESERVICE、208 RPL_TRACENEWTYPE、209 RPL_TRACECLASS、210 RPL_TRACERECONNECT、261 RPL_TRACELOG、262 RPL_TRACEEND
        LINKS への応答
            364 RPL_LINKS、365 RPL_ENDOFLINKS
        WHO への応答
            352 RPL_WHOREPLY、315 RPL_ENDOFWHO
        WHOIS への応答
            311 RPL_WHOISUSER、312 RPL_WHOISSERVER、313 RPL_WHOISOPERATOR、316 RPL_WHOISCHANOP、317 RPL_WHOISIDLE、318 RPL_ENDOFWHOIS、319 RPL_WHOISCHANNELS、301 RPL_AWAY
        WHOWAS への応答
            314 RPL_WHOWASUSER、369 RPL_ENDOFWHOWAS、406 ERR_WASNOSUCHNICK
        NAMES への応答
            353 RPL_NAMREPLY、366 RPL_ENDOFNAMES
        LIST への応答
            321 RPL_LISTSTART、322 RPL_LIST、323 RPL_LISTEND
        チャンネルの状態への応答
            324 RPL_CHANNELMODEIS、325 RPL_UNIQOPIS、331 RPL_NOTOPIC、332 RPL_TOPIC、346 RPL_INVITELIST、347 RPL_ENDOFINVITELIST、348 RPL_EXCEPTLIST、349 RPL_ENDOFEXCEPTLIST、367 RPL_BANLIST、368 RPL_ENDOFBANLIST
        INVITE への応答
            341 RPL_INVITING
        KILL への応答
            361 RPL_KILLDONE
        SUMMON への応答
            342 RPL_SUMMONING、445 ERR_SUMMONDISABLED
        USERS への応答
            392 RPL_USERSSTART、393 RPL_USERS、394 RPL_ENDOFUSERS、395 RPL_NOUSERS、446 ERR_USERSDISABLED
        USERHOST への応答
            302 RPL_USERHOST
        ISON への応答
            303 RPL_ISON
        AWAY への応答
            305 RPL_UNAWAY、306 RPL_NOWAWAY
        METADATA と WHOIS の拡張
            760 RPL_WHOISKEYVALUE、761 RPL_KEYVALUE、762 RPL_METADATAEND、764 ERR_METADATALIMIT、765 ERR_TARGETINVALID、766 ERR_NOMATCHINGKEY、767 ERR_KEYINVALID、768 ERR_KEYNOTSET、769 ERR_KEYNOPERMISSION
        MODE 照会への応答
            221 RPL_UMODEIS
        一般のエラー（IRC クライアントの行為が失敗したとき）
            401 ERR_NOSUCHNICK、402 ERR_NOSUCHSERVER、403 ERR_NOSUCHCHANNEL、404 ERR_CANNOTSENDTOCHAN、405 ERR_TOOMANYCHANNELS、407 ERR_TOOMANYTARGETS、408 ERR_NOSUCHSERVICE、409 ERR_NOORIGIN、411 ERR_NORECIPIENT、412 ERR_NOTEXTTOSEND、413 ERR_NOTOPLEVEL、414 ERR_WILDTOPLEVEL、415 ERR_BADMASK、421 ERR_UNKNOWNCOMMAND、424 ERR_FILEERROR、431 ERR_NONICKNAMEGIVEN、432 ERR_ERRONEUSNICKNAME、433 ERR_NICKNAMEINUSE、436 ERR_NICKCOLLISION、437 ERR_UNAVAILRESOURCE、441 ERR_USERNOTINCHANNEL、442 ERR_NOTONCHANNEL、443 ERR_USERONCHANNEL、444 ERR_NOLOGIN、451 ERR_NOTREGISTERED、461 ERR_NEEDMOREPARAMS、462 ERR_ALREADYREGISTRED、462 ERR_ALREADYREGISTERED、463 ERR_NOPERMFORHOST、464 ERR_PASSWDMISMATCH、465 ERR_YOUREBANNEDCREEP、466 ERR_YOUWILLBEBANNED、467 ERR_KEYSET、471 ERR_CHANNELISFULL、472 ERR_UNKNOWNMODE、473 ERR_INVITEONLYCHAN、474 ERR_BANNEDFROMCHAN、475 ERR_BADCHANNELKEY、476 ERR_BADCHANMASK、477 ERR_NOCHANMODES、478 ERR_BANLISTFULL、481 ERR_NOPRIVILEGES、482 ERR_CHANOPRIVSNEEDED、483 ERR_CANTKILLSERVER、484 ERR_RESTRICTED、485 ERR_UNIQOPRIVSNEEDED、485 ERR_UNIQOPPRIVSNEEDED、491 ERR_NOOPERHOST、492 ERR_NOSERVICEHOST、501 ERR_UMODEUNKNOWNFLAG、502 ERR_USERSDONTMATCH、263 RPL_TRYAGAIN

    本機能が受けるもの
        登録の列
            001 RPL_WELCOME、002 RPL_YOURHOST、003 RPL_CREATED、004 RPL_MYINFO、005 RPL_ISUPPORT、005 RPL_BOUNCE、010 RPL_BOUNCE
        SASL への応答
            900 RPL_LOGGEDIN、901 RPL_LOGGEDOUT、902 ERR_NICKLOCKED、903 RPL_SASLSUCCESS、904 ERR_SASLFAIL、905 ERR_SASLTOOLONG、906 ERR_SASLABORTED、907 ERR_SASLALREADY、908 RPL_SASLMECHS
        自分の状態への応答
            381 RPL_YOUREOPER、382 RPL_REHASHING、383 RPL_YOURESERVICE、384 RPL_MYPORTIS
        本機能自身の行為や照会への応答
            本機能が自動で送った AWAY への 305／306 と、自分の MODE 照会への 221 は本機能が受けて同報しない。それ以外の数値応答は、冒頭のとおり全クライアントへ同報される。自動AWAYの保留には `[irc] away_timeout`（既定30秒）の上限があり、超過時は警告を出して保留を外します（AWAY自体は再送しません）

    本機能が IRC クライアントへ送るもの
        登録を知らせる応答
            001 RPL_WELCOME、002 RPL_YOURHOST、003 RPL_CREATED、004 RPL_MYINFO、005 RPL_ISUPPORT（本機能自身のもの）
        接続の中で作るエラー
            451 ERR_NOTREGISTERED

    どのやり取りにも付随しないもの
        300 RPL_NONE、362 RPL_CLOSING、363 RPL_CLOSEEND

未決定の項目
    なし
