import asyncio
from tableflows.analysis import AnalysisRunner, run_analysis


async def main():
    runner = AnalysisRunner(
        model="gpt-4o",
        output_mode="concise",
        branch_depth=3,
    )
    result = await runner.run(
        datasets=[
            "tableflows/analysis/sample-data/company_profiles.json",
            "tableflows/analysis/sample-data/industry_background.txt",
            "tableflows/analysis/sample-data/dimensions.db",
            "tableflows/analysis/sample-data/financial_patent_facts.png",
        ],
        global_goal="Find the interesting trends in the data",
    )
    print("Success:", result.success)
    print("Insights:", result.pred_insights)
    print("Summary:", result.pred_summary)
    print("Execution time:", result.execution_time)


if __name__ == "__main__":
    asyncio.run(main())
