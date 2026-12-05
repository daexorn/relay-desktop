#![cfg_attr(
    all(target_os = "windows", not(debug_assertions)),
    windows_subsystem = "windows"
)]

mod app;
mod artifacts;
mod board;
mod limits;
mod math;
mod timeline;
mod ui;
use relay_desktop::{
    auth_browser, cluster, connection, gametest, images, model, storage, templates, uploads,
};

fn main() -> eframe::Result {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--version" || a == "-V") {
        println!("Relay {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    if let [_, mode, profile] = args.as_slice() {
        if mode == "--phone-tests" || mode == "--phone-pair" {
            let result = relay_desktop::phone_tests::profile(profile).and_then(|server| {
                if mode == "--phone-pair" {
                    println!("{}", relay_desktop::phone_tests::pair(&server)?);
                    Ok(())
                } else {
                    relay_desktop::phone_tests::serve(server)
                }
            });
            return result.map_err(|e| eframe::Error::AppCreation(e.into()));
        }
    }
    if let Some(i) = args.iter().position(|a| a == "--game-test") {
        // Debug entry: relay --game-test <scenario> <mods dir> <out dir>; writes <out>/result.json.
        let arg = |n: usize| args.get(i + n).cloned().unwrap_or_default();
        let job = gametest::Job {
            version: "1.21.8".into(),
            loader: String::new(),
            scenario: std::fs::read_to_string(arg(1)).unwrap_or_default(),
            timeout: std::time::Duration::from_secs(300),
            mods: arg(2).into(),
            out: arg(3).into(),
        };
        let cancel = std::sync::atomic::AtomicBool::new(false);
        let progress_file = job.out.join("progress.txt");
        let _ = std::fs::create_dir_all(&job.out);
        let result = gametest::run(&job, &cancel, &|m| {
            let _ = std::fs::write(&progress_file, m);
        })
        .unwrap_or_else(|e| serde_json::json!({"ok":false,"message":format!("{e:#}")}));
        let _ = std::fs::write(job.out.join("result.json"), result.to_string());
        return Ok(());
    }
    if std::env::args().any(|a| a == "--probe") {
        return connection::probe().map_err(|e| eframe::Error::AppCreation(e.into()));
    }
    let check_updates = args.len() == 1;
    let options = eframe::NativeOptions {
        viewport: eframe::egui::ViewportBuilder::default()
            .with_title("Relay")
            .with_inner_size(if args.iter().any(|a| a == "--demo-small") {
                [800., 660.]
            } else if args.iter().any(|a| a == "--demo-wide") {
                [1700., 900.]
            } else {
                [1180., 780.]
            })
            .with_min_inner_size([640.0, 460.0]),
        vsync: true,
        ..Default::default()
    };
    eframe::run_native(
        "Relay",
        options,
        Box::new(move |cc| {
            if check_updates {
                let ctx = cc.egui_ctx.clone();
                relay_desktop::updates::start(false, move |[major, minor, patch]| {
                    ctx.data_mut(|d| d.insert_temp(eframe::egui::Id::new(app::UPDATE_NOTICE_ID), format!("{major}.{minor}.{patch}")));
                    ctx.request_repaint();
                });
            }
            Ok(Box::new(app::RelayApp::new(cc)))
        }),
    )
}
